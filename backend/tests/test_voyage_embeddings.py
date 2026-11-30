"""Offline contract and failure tests for the public Voyage client."""

import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.services.voyage_embeddings import (
    DIMENSIONS, URL, VoyageEmbeddings, VoyageError, _vectors,
)


def response(status=200, payload=None, headers=None):
    return httpx.Response(
        status, json=payload, headers=headers,
        request=httpx.Request("POST", URL),
    )


def vector(value=1.0):
    return [value] + [0.0] * (DIMENSIONS - 1)


class VoyageEmbeddingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = AsyncMock(spec=httpx.AsyncClient)
        self.patched_key = patch.dict("os.environ", {"VOYAGE_API_KEY": "test-token"})
        self.patched_key.start()

    async def asyncTearDown(self):
        self.patched_key.stop()

    async def test_request_contract_and_ordered_response(self):
        self.client.post.return_value = response(payload={
            "data": [
                {"index": 1, "embedding": vector(2)},
                {"index": 0, "embedding": vector(1)},
            ],
            "usage": {"total_tokens": 17},
        })
        async with VoyageEmbeddings(client=self.client) as voyage:
            result = await voyage.embed(["first", "second"])
        self.assertEqual(result, {"vectors": [vector(1), vector(2)], "total_tokens": 17})
        args, kwargs = self.client.post.call_args
        self.assertEqual(args, (URL,))
        self.assertEqual(kwargs["json"], {
            "input": ["first", "second"], "model": "voyage-4",
            "input_type": "document", "truncation": False,
            "output_dimension": 1024, "output_dtype": "float",
        })
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token")

    async def test_spending_limit_429_is_terminal_and_safe(self):
        self.client.post.return_value = response(
            429, {"error": {"message": "Spending limit reached. secret provider text"}},
            {"Retry-After": "120"},
        )
        async with VoyageEmbeddings(client=self.client) as voyage:
            with self.assertRaises(VoyageError) as raised:
                await voyage.embed(["public text"])
        error = raised.exception
        self.assertTrue(error.billing)
        self.assertTrue(error.fatal)
        self.assertEqual(error.status_code, 429)
        self.assertEqual(error.retry_after, 120)
        self.assertNotIn("secret provider text", str(error))

    async def test_rate_limit_is_retryable(self):
        self.client.post.return_value = response(429, {"error": "rate limit"})
        async with VoyageEmbeddings(client=self.client) as voyage:
            with self.assertRaises(VoyageError) as raised:
                await voyage.embed(["public text"])
        self.assertFalse(raised.exception.fatal)
        self.assertFalse(raised.exception.billing)

    async def test_payment_required_is_terminal(self):
        self.client.post.return_value = response(402, {"error": "unknown"})
        async with VoyageEmbeddings(client=self.client) as voyage:
            with self.assertRaises(VoyageError) as raised:
                await voyage.embed(["public text"])
        self.assertTrue(raised.exception.billing)

    async def test_budget_quota_variants_never_retry_as_rate_limits(self):
        for message in ("Budget exceeded", "maximum monthly spend reached", "insufficient_quota",
                        "credit balance exhausted", "usage limit exceeded"):
            self.client.post.return_value = response(429, {"detail": "ignored", "message": message})
            async with VoyageEmbeddings(client=self.client) as voyage:
                with self.subTest(message=message), self.assertRaises(VoyageError) as raised:
                    await voyage.embed(["public text"])
            self.assertTrue(raised.exception.billing)

    async def test_detail_and_plaintext_spending_caps_are_also_terminal(self):
        errors = [response(429, {"detail": "Organization spending limit exceeded"}),
                  httpx.Response(429, text="Monthly budget exhausted", request=httpx.Request("POST", URL))]
        for failure in errors:
            self.client.post.return_value = failure
            async with VoyageEmbeddings(client=self.client) as voyage:
                with self.assertRaises(VoyageError) as raised:
                    await voyage.embed(["public text"])
            self.assertTrue(raised.exception.billing)
            self.assertTrue(raised.exception.fatal)

    async def test_malformed_or_incomplete_vectors_are_rejected(self):
        cases = [
            {"data": [{"index": 0, "embedding": vector()}], "usage": {"total_tokens": 0}},
            {"data": [{"index": 1, "embedding": vector()}], "usage": {"total_tokens": 1}},
            {"data": [{"index": 0, "embedding": vector()[:-1]}], "usage": {"total_tokens": 1}},
            {"data": [{"index": 0, "embedding": [0] * 1024}], "usage": {"total_tokens": 1}},
        ]
        async with VoyageEmbeddings(client=self.client) as voyage:
            for payload in cases:
                with self.subTest(payload=payload.get("usage")):
                    self.client.post.return_value = response(payload=payload)
                    with self.assertRaises(VoyageError) as raised:
                        await voyage.embed(["public text"])
                    self.assertTrue(raised.exception.fatal)
        with self.assertRaises(VoyageError):
            _vectors({"data": [{"index": 0, "embedding": [float("nan")] + [0] * 1023}],
                      "usage": {"total_tokens": 1}}, 1)

    async def test_network_failure_is_retryable_and_safe(self):
        self.client.post.side_effect = httpx.ConnectError("internal secret")
        async with VoyageEmbeddings(client=self.client) as voyage:
            with self.assertRaises(VoyageError) as raised:
                await voyage.embed(["public text"])
        self.assertFalse(raised.exception.fatal)
        self.assertNotIn("internal secret", str(raised.exception))

    async def test_invalid_input_and_missing_key_do_not_send(self):
        async with VoyageEmbeddings(client=self.client) as voyage:
            with self.assertRaises(ValueError):
                await voyage.embed([""])
            with patch.dict("os.environ", {"VOYAGE_API_KEY": ""}):
                with self.assertRaises(VoyageError) as raised:
                    await voyage.embed(["public text"])
        self.assertTrue(raised.exception.fatal)
        self.client.post.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
