import json
import math
import unittest
from unittest.mock import patch

import httpx

from app.services.embeddings import BATCH_SIZE, DIMENSIONS, EmbeddingError, embed_texts


AsyncClient = httpx.AsyncClient
API_KEY = "fake-embedding-key-do-not-send"


def embedding(*, first: float = 3.0, second: float = 4.0) -> dict:
    return {"values": [first, second] + [0.0] * (DIMENSIONS - 2)}


class EmbeddingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch("app.services.embeddings.config.GEMINI_API_KEY", API_KEY)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def call(self, texts, upstream, *, task_type="RETRIEVAL_DOCUMENT"):
        def make_client(**kwargs):
            self.assertEqual(kwargs, {"timeout": 60})
            return AsyncClient(transport=httpx.MockTransport(upstream))

        with patch("app.services.embeddings.httpx.AsyncClient", side_effect=make_client):
            return await embed_texts(texts, task_type=task_type)

    async def test_empty_input_does_not_call_provider(self):
        with patch("app.services.embeddings.httpx.AsyncClient") as client:
            self.assertEqual(await embed_texts([]), [])
            client.assert_not_called()

    async def test_batch_request_order_configuration_and_normalization(self):
        requests = []
        texts = ["공개 의약품 효능", "공개 의약품 주의사항"]

        def upstream(request):
            requests.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
            self.assertEqual(
                request.url.path,
                "/v1beta/models/gemini-embedding-001:batchEmbedContents",
            )
            self.assertEqual(str(request.url.query, "ascii"), "")
            self.assertNotIn(API_KEY, str(request.url))
            self.assertEqual(request.headers["x-goog-api-key"], API_KEY)
            self.assertNotIn("authorization", request.headers)
            body = json.loads(request.content)
            self.assertEqual(list(body), ["requests"])
            self.assertEqual([item["content"]["parts"][0]["text"] for item in body["requests"]], texts)
            for item in body["requests"]:
                self.assertEqual(item["model"], "models/gemini-embedding-001")
                self.assertEqual(item["taskType"], "RETRIEVAL_DOCUMENT")
                self.assertEqual(item["outputDimensionality"], 768)
                self.assertNotIn("embedContentConfig", item)
            return httpx.Response(200, json={"embeddings": [
                embedding(first=3, second=4), embedding(first=0, second=5),
            ]})

        vectors = await self.call(texts, upstream)
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(vectors), 2)
        self.assertEqual(len(vectors[0]), DIMENSIONS)
        self.assertAlmostEqual(vectors[0][0], 0.6)
        self.assertAlmostEqual(vectors[0][1], 0.8)
        self.assertAlmostEqual(vectors[1][1], 1.0)
        self.assertAlmostEqual(math.hypot(*vectors[0]), 1.0)

    async def test_large_input_is_split_into_ordered_batch_calls(self):
        sizes = []
        texts = [f"공개 텍스트 {i}" for i in range(BATCH_SIZE + 3)]

        def upstream(request):
            batch = json.loads(request.content)["requests"]
            sizes.append(len(batch))
            self.assertEqual(batch[0]["content"]["parts"][0]["text"], texts[sum(sizes[:-1])])
            return httpx.Response(200, json={"embeddings": [embedding() for _ in batch]})

        vectors = await self.call(texts, upstream)
        self.assertEqual(sizes, [BATCH_SIZE, 3])
        self.assertEqual(len(vectors), len(texts))

    async def test_query_task_type_is_forwarded(self):
        def upstream(request):
            entry = json.loads(request.content)["requests"][0]
            self.assertEqual(entry["taskType"], "RETRIEVAL_QUERY")
            return httpx.Response(200, json={"embeddings": [embedding()]})

        self.assertEqual(len(await self.call(["질문"], upstream, task_type="RETRIEVAL_QUERY")), 1)

    async def test_input_and_configuration_validation_precede_network(self):
        for texts in ("문자열", [""], ["   "], [None], ["정상", 3]):
            with self.subTest(texts=texts), patch("app.services.embeddings.httpx.AsyncClient") as client:
                with self.assertRaises(ValueError):
                    await embed_texts(texts)
                client.assert_not_called()
        with patch("app.services.embeddings.httpx.AsyncClient") as client:
            with self.assertRaises(ValueError):
                await embed_texts(["문장"], task_type="NOT_A_TASK")
            client.assert_not_called()
        with patch("app.services.embeddings.config.GEMINI_API_KEY", ""):
            with patch("app.services.embeddings.httpx.AsyncClient") as client:
                with self.assertRaises(EmbeddingError) as caught:
                    await embed_texts(["문장"])
                self.assertIsNone(caught.exception.status_code)
                client.assert_not_called()

    async def test_upstream_status_is_preserved_and_no_provider_detail_leaks(self):
        for status in (400, 401, 403, 404, 429, 500, 503):
            with self.subTest(status=status):
                calls = []

                def upstream(request):
                    calls.append(request)
                    return httpx.Response(
                        status,
                        headers={"Retry-After": "2.5"} if status == 429 else {},
                        json={"error": f"private provider detail {API_KEY}"},
                    )

                with self.assertRaises(EmbeddingError) as caught:
                    await self.call(["문장"], upstream)
                self.assertEqual(len(calls), 1)  # No automatic retry, including 429.
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(caught.exception.retry_after, 2.5 if status == 429 else None)
                self.assertNotIn("private provider detail", str(caught.exception))
                self.assertNotIn(API_KEY, str(caught.exception))

    async def test_retry_after_invalid_or_nonfinite_is_ignored(self):
        for header in ("nonsense", "NaN", "Infinity"):
            with self.subTest(header=header):
                with self.assertRaises(EmbeddingError) as caught:
                    await self.call(
                        ["문장"],
                        lambda _request: httpx.Response(429, headers={"Retry-After": header}),
                    )
                self.assertIsNone(caught.exception.retry_after)

    async def test_malformed_response_is_rejected(self):
        invalid_payloads = [
            None,
            [],
            {},
            {"embeddings": []},
            {"embeddings": [embedding(), embedding()]},
            {"embeddings": [None]},
            {"embeddings": [{}]},
            {"embeddings": [{"values": []}]},
            {"embeddings": [{"values": [1.0] * 3072}]},
            {"embeddings": [{"values": [0.0] * DIMENSIONS}]},
        ]
        for value in (float("nan"), float("inf"), "0", True):
            bad = embedding()
            bad["values"][0] = value
            invalid_payloads.append({"embeddings": [bad]})
        for payload in invalid_payloads:
            with self.subTest(payload_type=type(payload)):
                with self.assertRaises(EmbeddingError) as caught:
                    await self.call(
                        ["문장"],
                        lambda _request: httpx.Response(200, content=json.dumps(payload).encode()),
                    )
                self.assertIsNone(caught.exception.status_code)
                self.assertNotIn(API_KEY, str(caught.exception))

    async def test_invalid_json_and_transport_errors_are_sanitized(self):
        with self.assertRaises(EmbeddingError) as caught:
            await self.call(["문장"], lambda _request: httpx.Response(200, text="not JSON"))
        self.assertIn("invalid", str(caught.exception))

        for error in (httpx.ConnectError, httpx.ReadTimeout):
            with self.subTest(error=error):
                def upstream(request):
                    raise error(f"provider detail {API_KEY}", request=request)

                with self.assertRaises(EmbeddingError) as caught:
                    await self.call(["문장"], upstream)
                self.assertIsNone(caught.exception.status_code)
                self.assertNotIn(API_KEY, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
