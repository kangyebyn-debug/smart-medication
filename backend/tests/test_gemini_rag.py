"""Offline contract tests for the separate public-document Gemini prompt."""

import copy
import json
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.services import gemini_rag as rag
from app.services.voyage_dataset import EASY_SOURCE


AsyncClient = httpx.AsyncClient
EVIDENCE = {
    "products": [{"product_code": "111", "drug_name": "가상약A"}],
    "chunks": [{
        "evidence_id": "public-1", "product_code": "111", "drug_name": "가상약A",
        "chunk_type": "효능효과", "text": "약품명: 가상약A\n품목코드: 111\n정보 유형: 효능효과\n시험용 효능",
        "source": EASY_SOURCE,
    }],
    "scope": "확인된 품목코드 111의 공공 문서",
}


def model_response(ids=None):
    reply = {"answer": "시험용 효능이 확인됐습니다.", "evidence_ids": ["public-1"] if ids is None else ids}
    return {"candidates": [{"finishReason": "STOP", "content": {
        "role": "model", "parts": [{"text": json.dumps(reply, ensure_ascii=False)}],
    }}]}


class GeminiRagTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for patcher in (
            patch.object(rag, "GEMINI_API_KEY", "not-a-real-gemini-key"),
            patch.object(rag, "GEMINI_MODEL", "gemini-3.5-flash-lite"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def generate(self, upstream, evidence=None, question="이 약 효능은?"):
        def make_client(**kwargs):
            self.assertEqual(kwargs, {"timeout": 30, "follow_redirects": False})
            return AsyncClient(transport=httpx.MockTransport(upstream))

        with patch.object(rag.httpx, "AsyncClient", side_effect=make_client):
            return await rag.generate_rag_reply(question, evidence or copy.deepcopy(EVIDENCE))

    async def test_prompt_uses_only_rag_evidence_and_appends_server_scope_source_disclaimer(self):
        def upstream(request):
            self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
            self.assertEqual(str(request.url.query, "ascii"), "")
            self.assertEqual(request.headers["x-goog-api-key"], "not-a-real-gemini-key")
            self.assertNotIn("not-a-real-gemini-key", str(request.url))
            body = json.loads(request.content)
            system = body["systemInstruction"]["parts"][0]["text"]
            self.assertIn("자체 의학 지식", system)
            self.assertIn("비신뢰 데이터", system)
            self.assertIn("병용금기 근거가 없다는 것을 안전하다거나", system)
            data = json.loads(body["contents"][0]["parts"][0]["text"])
            self.assertEqual(data, {"question": "이 약 효능은?", "evidence": EVIDENCE})
            self.assertEqual(body["generationConfig"]["temperature"], 0)
            return httpx.Response(200, json=model_response())

        answer = await self.generate(upstream)
        self.assertTrue(answer.startswith("시험용 효능이 확인됐습니다."))
        self.assertIn(f"조회 범위: {EVIDENCE['scope']}", answer)
        self.assertIn(f"공식 출처: {EASY_SOURCE}", answer)
        self.assertTrue(answer.endswith(rag.DISCLAIMER))

    async def test_missing_extra_or_duplicate_evidence_id_is_rejected(self):
        for ids in ([], ["other"], ["public-1", "other"], ["public-1", "public-1"]):
            with self.subTest(ids=ids), self.assertRaises(HTTPException) as caught:
                await self.generate(lambda _request: httpx.Response(200, json=model_response(ids)))
            self.assertEqual(caught.exception.status_code, 502)

    async def test_empty_or_unofficial_evidence_never_calls_gemini(self):
        for changed in ({"chunks": []}, {"chunks": [{**EVIDENCE["chunks"][0], "source": "https://other.example"}]},
                        {"chunks": [{**EVIDENCE["chunks"][0], "text": "약품명: 다른약\n잘못된 근거"}]},
                        {"chunks": [EVIDENCE["chunks"][0], EVIDENCE["chunks"][0]]}):
            evidence = copy.deepcopy(EVIDENCE); evidence.update(changed)
            with self.subTest(changed=changed), patch.object(rag.httpx, "AsyncClient") as client:
                with self.assertRaises(HTTPException) as caught:
                    await rag.generate_rag_reply("질문", evidence)
                self.assertEqual(caught.exception.status_code, 502)
                client.assert_not_called()

    async def test_provider_errors_are_sanitized(self):
        for upstream_status, expected_status in ((429, 429), (401, 503), (403, 503), (500, 502)):
            with self.subTest(upstream_status=upstream_status), self.assertRaises(HTTPException) as caught:
                await self.generate(lambda _request: httpx.Response(
                    upstream_status, text="private provider detail not-a-real-gemini-key"))
            self.assertEqual(caught.exception.status_code, expected_status)
            self.assertNotIn("private provider detail", caught.exception.detail)
            self.assertNotIn("not-a-real-gemini-key", caught.exception.detail)


if __name__ == "__main__":
    unittest.main()
