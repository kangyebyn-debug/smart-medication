"""Offline safety tests for product-code-scoped public RAG retrieval."""

import json
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.services import rag_evidence as rag
from app.services.pinecone_full import PineconeFullError
from app.services.voyage_dataset import EASY_SOURCE, INTERACTION_SOURCE


AsyncClient = httpx.AsyncClient
PRODUCT_A = {"product_code": "111", "drug_name": "가상약A"}
PRODUCT_B = {"product_code": "222", "drug_name": "가상약B"}
HOST = "example.svc.us-east-1.pinecone.io"


def vector():
    return [1.0] + [0.0] * 1023


def embedding_response(count):
    return {"model": "voyage-4", "data": [
        {"index": i, "embedding": vector()} for i in range(count)
    ], "usage": {"total_tokens": 12}}


def document(product=PRODUCT_A, kind="효능효과", body="시험용 공공 근거", source=EASY_SOURCE, record_id="a"):
    text = (f"약품명: {product['drug_name']}\n품목코드: {product['product_code']}\n"
            f"정보 유형: {kind}\n{body}")
    return {"id": record_id, "score": 0.9, "metadata": {
        "product_code": product["product_code"], "drug_name": product["drug_name"],
        "chunk_type": kind, "text": text, "source": source,
    }}


def interaction(product=PRODUCT_A, record_id="interaction-a", extra=""):
    body = ("대상 약 성분: 성분A\n상대 약 성분: 성분B\n금기 사유:\n"
            "시험용 금기 사유\n상대 품목 목록:\n"
            "- 품목코드: 222 | 약품명: 가상약B\n"
            "- 품목코드: 999 | 약품명: 다른약" + extra)
    return document(product, "병용금기", body, INTERACTION_SOURCE, record_id)


class FakePinecone:
    def __init__(self, payloads=None, error=None):
        self.payloads = list(payloads or [])
        self.error = error
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def describe_index(self):
        if self.error:
            raise self.error
        return {"status": {"ready": True}, "host": HOST}

    async def _request(self, method, url, *, body=None):
        self.requests.append((method, url, json.loads(body)))
        return self.payloads.pop(0)


class RagEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"VOYAGE_API_KEY": "not-a-real-key"})
        env.start()
        self.addCleanup(env.stop)

    async def collect(self, question, products, pinecone, embedding=None):
        def make_client(**kwargs):
            self.assertEqual(kwargs, {"timeout": 30, "follow_redirects": False})

            def upstream(request):
                self.assertEqual(request.url.host, "api.voyageai.com")
                self.assertEqual(request.url.path, "/v1/embeddings")
                self.assertNotIn("not-a-real-key", str(request.url))
                body = json.loads(request.content)
                self.assertEqual(body["input_type"], "query")
                self.assertEqual(body["model"], "voyage-4")
                self.assertEqual(body["output_dimension"], 1024)
                self.assertNotIn(question, json.dumps(body, ensure_ascii=False))
                payload = embedding or embedding_response(len(body["input"]))
                return httpx.Response(200, content=json.dumps(payload, allow_nan=True).encode())

            return AsyncClient(transport=httpx.MockTransport(upstream))

        with (patch.object(rag.httpx, "AsyncClient", side_effect=make_client),
              patch.object(rag, "PineconeFull", return_value=pinecone)):
            return await rag.collect_rag_evidence(question, products)

    async def test_confirmed_product_query_filters_and_returns_official_chunk(self):
        pinecone = FakePinecone([{"matches": [document()]}])
        result = await self.collect("이 약 효능은?", [{**PRODUCT_A, "ignored": "value"}], pinecone)
        self.assertEqual(result["products"], [PRODUCT_A])
        self.assertEqual(result["chunks"][0]["evidence_id"], "a")
        self.assertEqual(result["chunks"][0]["source"], EASY_SOURCE)
        self.assertIn("안전하거나", result["scope"])
        self.assertEqual(len(pinecone.requests), 1)
        method, url, body = pinecone.requests[0]
        self.assertEqual((method, url), ("POST", f"https://{HOST}/query"))
        self.assertEqual(body["namespace"], "public-drugs")
        self.assertEqual(body["topK"], 8)
        self.assertIs(body["includeMetadata"], True)
        self.assertEqual(body["filter"], {"$and": [
            {"product_code": {"$eq": "111"}}, {"chunk_type": {"$eq": "효능효과"}},
        ]})
        self.assertEqual(len(body["vector"]), 1024)

    async def test_single_product_interaction_never_calls_providers(self):
        with (patch.object(rag, "_embed_queries") as embedding,
              patch.object(rag, "PineconeFull") as pinecone):
            result = await rag.collect_rag_evidence("이 약 같이 먹어도 되나?", [PRODUCT_A])
        self.assertEqual(result["chunks"], [])
        self.assertIn("비교 상대 약품", result["scope"])
        embedding.assert_not_called()
        pinecone.assert_not_called()

    async def test_single_product_can_retrieve_warnings_without_claiming_safe_to_take(self):
        row = document(kind="주의사항", body="시험용 주의사항", record_id="warning-a")
        result = await self.collect("이 약 먹어도 되나?", [PRODUCT_A],
                                    FakePinecone([{"matches": [row]}]))
        self.assertEqual(result["chunks"][0]["chunk_type"], "주의사항")
        self.assertIn("근거 미발견은 안전하거나", result["scope"])

    async def test_interaction_rows_are_exact_counterparts_only(self):
        pinecone = FakePinecone([{"matches": [interaction()]}, {"matches": []}])
        result = await self.collect("두 약 같이 먹어도 되나?", [PRODUCT_A, PRODUCT_B], pinecone)
        self.assertEqual(len(result["chunks"]), 1)
        text = result["chunks"][0]["text"]
        self.assertIn("품목코드: 222 | 약품명: 가상약B", text)
        self.assertNotIn("품목코드: 999", text)
        self.assertNotIn("다른약", text)
        self.assertEqual([request[2]["filter"]["$and"][0]["product_code"]["$eq"]
                          for request in pinecone.requests], ["111", "222"])

    async def test_no_matching_counterpart_is_not_a_safety_claim(self):
        item = interaction()
        item["metadata"]["text"] = item["metadata"]["text"].replace(
            "- 품목코드: 222 | 약품명: 가상약B\n", "")
        pinecone = FakePinecone([{"matches": [item]}, {"matches": []}])
        result = await self.collect("같이 복용?", [PRODUCT_A, PRODUCT_B], pinecone)
        self.assertEqual(result["chunks"], [])
        self.assertIn("근거 미발견은 안전하거나", result["scope"])

    async def test_split_contraindication_reason_is_not_treated_as_complete(self):
        item = interaction()
        item["metadata"]["text"] = item["metadata"]["text"].replace(
            "금기 사유:\n", "금기 사유:\n금기 사유 분할: 000001/000002\n")
        result = await self.collect("함께 먹어도?", [PRODUCT_A, PRODUCT_B],
                                    FakePinecone([{"matches": [item]}, {"matches": []}]))
        self.assertEqual(result["chunks"], [])

    async def test_namespace_duplicate_id_and_response_size_fail_closed(self):
        large = document(body="가" * 20_000)
        for payload in (
            {"namespace": "wrong-namespace", "matches": [document()]},
            {"matches": [document(), document()]},
            {"matches": [large]},
        ):
            with self.subTest(payload=payload.get("namespace", len(payload["matches"]))):
                with self.assertRaises(HTTPException) as caught:
                    await self.collect("효능은?", [PRODUCT_A], FakePinecone([payload]))
                self.assertEqual(caught.exception.status_code, 502)

    async def test_all_eight_matches_validated_then_at_most_four_used(self):
        matches = [document(record_id=f"doc-{index}") for index in range(8)]
        for index, item in enumerate(matches):
            item["score"] = 1 - index / 10
        result = await self.collect("효능은?", [PRODUCT_A], FakePinecone([{"matches": matches}]))
        self.assertEqual([item["evidence_id"] for item in result["chunks"]],
                         ["doc-0", "doc-1", "doc-2", "doc-3"])

    async def test_all_top_matches_are_checked_even_if_first_is_valid(self):
        cases = []
        row = document(); row["metadata"]["product_code"] = "999"; cases.append(row)
        row = document(); row["metadata"]["drug_name"] = "다른약"; cases.append(row)
        row = document(); row["metadata"]["text"] = row["metadata"]["text"].replace("품목코드: 111", "품목코드: 999"); cases.append(row)
        row = document(); row["metadata"]["text"] = row["metadata"]["text"].replace("약품명: 가상약A", "약품명: 다른약"); cases.append(row)
        row = document(); row["metadata"]["source"] = "https://unapproved.example"; cases.append(row)
        row = document(); row["metadata"]["source"] = INTERACTION_SOURCE; cases.append(row)
        for bad in cases:
            with self.subTest(bad=bad):
                pinecone = FakePinecone([{"matches": [document(record_id="valid"), bad]}])
                with self.assertRaises(HTTPException) as caught:
                    await self.collect("효능은?", [PRODUCT_A], pinecone)
                self.assertEqual(caught.exception.status_code, 502)

    async def test_malformed_or_wrong_named_counterpart_rejected(self):
        for suffix in ("\n- 품목코드: 222 | 약품명: 다른이름", "\nnot an interaction row"):
            with self.subTest(suffix=suffix):
                pinecone = FakePinecone([{"matches": [interaction(extra=suffix)]}])
                with self.assertRaises(HTTPException) as caught:
                    await self.collect("함께?", [PRODUCT_A, PRODUCT_B], pinecone)
                self.assertEqual(caught.exception.status_code, 502)

    async def test_invalid_embedding_vector_and_provider_errors_are_safe(self):
        for bad_vector in ([1.0] * 768, [0.0] * 1024, [float("nan")] * 1024):
            with self.subTest(length=len(bad_vector)):
                payload = embedding_response(1)
                payload["data"][0]["embedding"] = bad_vector
                with self.assertRaises(HTTPException) as caught:
                    await self.collect("효능은?", [PRODUCT_A], FakePinecone(), payload)
                self.assertEqual(caught.exception.status_code, 502)
        pinecone = FakePinecone(error=PineconeFullError("private provider detail", status_code=429))
        with self.assertRaises(HTTPException) as caught:
            await self.collect("효능은?", [PRODUCT_A], pinecone)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertNotIn("private provider detail", caught.exception.detail)
        pinecone = FakePinecone(error=PineconeFullError("private key detail", fatal=True))
        with self.assertRaises(HTTPException) as caught:
            await self.collect("효능은?", [PRODUCT_A], pinecone)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertNotIn("private key detail", caught.exception.detail)

    async def test_empty_results_and_input_limit(self):
        result = await self.collect("효능은?", [PRODUCT_A], FakePinecone([{"matches": []}]))
        self.assertEqual(result["chunks"], [])
        with self.assertRaises(ValueError):
            await rag.collect_rag_evidence("효능은?", [PRODUCT_A] * 5)

    async def test_voyage_http_errors_are_sanitized_before_pinecone(self):
        for upstream_status, expected_status in ((429, 429), (401, 503), (500, 502)):
            def make_client(**_kwargs):
                return AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(
                    upstream_status, text="private provider detail not-a-real-key")))

            with (self.subTest(upstream_status=upstream_status),
                  patch.object(rag.httpx, "AsyncClient", side_effect=make_client),
                  patch.object(rag, "PineconeFull") as pinecone,
                  self.assertRaises(HTTPException) as caught):
                await rag.collect_rag_evidence("효능은?", [PRODUCT_A])
            self.assertEqual(caught.exception.status_code, expected_status)
            self.assertNotIn("private provider detail", caught.exception.detail)
            self.assertNotIn("not-a-real-key", caught.exception.detail)
            pinecone.assert_not_called()


if __name__ == "__main__":
    unittest.main()
