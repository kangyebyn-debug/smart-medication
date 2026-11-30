import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from fastapi import HTTPException

from app.auth import CurrentUser, get_current_user
from app.main import app
from app.services.chat_identification import prepare_identification
from app.services.product_identity import ProductIdentityIndex
from scripts.build_drug_identity_index import build_index
from tests.test_product_identity import checkpoint


AsyncClient = httpx.AsyncClient


class FakeIndex:
    def __init__(self):
        self.products = {
            str(code): {"product_code": str(code), "drug_name": f"가상정{code}",
                        "form": "정제", "strength": f"{code}mg", "ingredients": "시험성분"}
            for code in range(1, 12)
        }

    def get_product(self, code):
        return self.products.get(code)

    def matches(self, code, mention):
        if mention == "가상약":
            return code in ("1", "2")
        if mention == "다른약":
            return code in ("3", "4")
        if mention == "시험성분":
            return code in self.products
        return self.products.get(code, {}).get("drug_name") == mention

    def identify(self, text):
        if text == "알수없는약 먹었는데":
            return [{"mention": "알수없는약", "total": 0, "candidates": []}]
        if text == "가상약과 다른약 같이 먹나요?":
            return [self.group("가상약", ["1", "2"]), self.group("다른약", ["3", "4"])]
        if text == "시험성분 먹나요?":
            return [self.group("시험성분", list(self.products))]
        if text == "가상약 효능?":
            return [self.group("가상약", ["1", "2"])]
        codes = [code for code, product in self.products.items() if text == product["drug_name"]]
        return [self.group(text, codes)] if codes else []

    def group(self, mention, codes):
        return {"mention": mention, "total": len(codes),
                "candidates": [self.products[code] for code in codes[:8]]}

    def search(self, mention):
        return self.group(mention, [])


class ChatIdentificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.index = FakeIndex()
        self.user = CurrentUser(id=uuid4(), access_token="offline-user-token")
        self.session_id = str(uuid4())
        self.path = f"/chat/sessions/{self.session_id}/messages"
        self.state = {"pending": None, "revision": 0, "messages": [], "rpc": [], "hidden": False}
        app.dependency_overrides[get_current_user] = lambda: self.user
        self.addCleanup(app.dependency_overrides.pop, get_current_user)
        patches = [
            patch("app.services.chat_identification.get_identity_index", return_value=self.index),
            patch("app.services.chat_identification.identify_drug_mentions", side_effect=self.index.identify),
            patch("app.services.chat_store.SUPABASE_URL", "https://offline.supabase.co"),
            patch("app.services.chat_store.SUPABASE_PUBLISHABLE_KEY", "offline-public-key"),
            patch("app.services.saved_drugs.SUPABASE_URL", "https://offline.supabase.co"),
            patch("app.services.saved_drugs.SUPABASE_PUBLISHABLE_KEY", "offline-public-key"),
            patch("app.services.chat_store.httpx.AsyncClient", side_effect=lambda **kw: AsyncClient(
                transport=httpx.MockTransport(self.storage))),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rag = AsyncMock(return_value={"chunks": [{"evidence_id": "doc-1"}]})
        self.model = AsyncMock(return_value="정확히 확인한 가상 근거 설명")
        self.legacy = AsyncMock(return_value={"pairs": []})
        for name, mock in (("collect_rag_evidence", self.rag), ("generate_rag_reply", self.model),
                           ("collect_chat_evidence", self.legacy)):
            patcher = patch(f"app.routers.chat.{name}", mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def storage(self, request):
        self.assertEqual(request.headers["authorization"], f"Bearer {self.user.access_token}")
        self.assertEqual(request.headers["apikey"], "offline-public-key")
        if request.url.path == "/rest/v1/chat_sessions":
            self.assertEqual(request.url.params["user_id"], f"eq.{self.user.id}")
            return httpx.Response(200, json=[] if self.state["hidden"] else [{
                "id": self.session_id, "title": None, "created_at": "2026-11-30T00:00:00Z",
                "pending_identification": copy.deepcopy(self.state["pending"]),
                "identification_revision": self.state["revision"],
            }])
        if request.url.path == "/rest/v1/rpc/complete_chat_identification":
            body = json.loads(request.content)
            self.state["rpc"].append(body)
            if self.state.get("conflict") or body["p_expected_revision"] != self.state["revision"]:
                return httpx.Response(409, json={"message": "private conflict"})
            if self.state.get("fail_save"):
                return httpx.Response(403, json={"message": "private failure"})
            self.assertEqual(body["p_session_id"], self.session_id)
            self.state["pending"] = body["p_pending"]
            self.state["revision"] += 1
            self.state["messages"].extend(body["p_messages"])
            return httpx.Response(200, json=body["p_messages"][::-1])
        if request.url.path == "/rest/v1/chat_messages":
            if request.method == "GET":
                rows = self.state["messages"] if request.url.params["offset"] == "0" else []
                return httpx.Response(200, json=rows)
            rows = json.loads(request.content)
            self.state["messages"].extend(rows)
            return httpx.Response(201, json=rows)
        if request.url.path == "/rest/v1/saved_drugs":
            rows = self.state.get("registered", []) if request.url.params["offset"] == "0" else []
            return httpx.Response(200, json=rows)
        self.fail(f"unexpected storage path {request.url.path}")

    async def send(self, content):
        async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(self.path, json={"content": content})

    async def test_unique_product_proceeds_without_confirmation(self):
        response = await self.send("가상정1")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["content"], self.model.return_value)
        self.rag.assert_awaited_once_with("가상정1", [self.index.products["1"]])
        self.assertIsNone(self.state["pending"])
        self.assertEqual(len(self.state["messages"]), 2)
        self.legacy.assert_not_awaited()

    async def test_unknown_product_no_retrieval_no_model_no_saved_drug_fallback(self):
        response = await self.send("알수없는약 먹었는데")
        self.assertEqual(response.status_code, 201)
        self.assertIn("확인된 제품을 찾지 못했습니다", response.json()["content"])
        self.rag.assert_not_awaited()
        self.model.assert_not_awaited()
        self.legacy.assert_not_awaited()

    async def test_named_registered_product_keeps_legacy_dur_flow(self):
        self.state["registered"] = [{"drug_name": "가상정1", "product_code": "1"}]
        response = await self.send("가상정1")
        self.assertEqual(response.status_code, 201)
        self.assertIn("등록된 약이 2개 미만", response.json()["content"])
        self.legacy.assert_awaited_once_with(self.user)
        self.rag.assert_not_awaited()
        self.model.assert_not_awaited()

    async def test_exact_named_saved_product_without_optional_code_keeps_old_flow(self):
        self.state["registered"] = [{"drug_name": "가상정1", "product_code": None}]
        response = await self.send("가상정1")
        self.assertEqual(response.status_code, 201)
        self.legacy.assert_awaited_once_with(self.user)
        self.rag.assert_not_awaited()

    async def test_similar_named_saved_product_is_not_assumed_to_be_the_same_product(self):
        self.state["registered"] = [{"drug_name": "가상정", "product_code": None}]
        response = await self.send("가상정1")
        self.assertEqual(response.status_code, 201)
        self.legacy.assert_not_awaited()
        self.rag.assert_awaited_once()

    async def test_many_candidates_persist_and_resume_after_history_reload(self):
        first = await self.send("가상약 효능?")
        self.assertEqual(first.status_code, 201)
        self.assertIn("1. 가상정1", first.json()["content"])
        self.assertIn("2mg", first.json()["content"])
        pending = copy.deepcopy(self.state["pending"])
        self.rag.assert_not_awaited()
        async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            history = await client.get(self.path)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.json()), 2)
        self.assertEqual(self.state["pending"], pending)
        second = await self.send("2번")
        self.assertEqual(second.status_code, 201)
        self.rag.assert_awaited_once_with("가상약 효능?", [self.index.products["2"]])
        self.assertIsNone(self.state["pending"])
        self.assertEqual(self.state["revision"], 2)

    async def test_two_drug_groups_ask_separately_and_keep_both_confirmations(self):
        await self.send("가상약과 다른약 같이 먹나요?")
        second = await self.send("1")
        self.assertIn("다른약", second.json()["content"])
        self.rag.assert_not_awaited()
        await self.send("2번으로 할게요")
        self.rag.assert_awaited_once_with("가상약과 다른약 같이 먹나요?", [
            self.index.products["1"], self.index.products["4"],
        ])

    async def test_invalid_number_and_wrong_drug_cannot_replace_candidate(self):
        await self.send("가상약 효능?")
        for reply in ("9번", "500mg", "가상정3"):
            response = await self.send(reply)
            self.assertIn("선택을 확정하지 못했습니다", response.json()["content"])
            self.assertIsNotNone(self.state["pending"])
        self.rag.assert_not_awaited()
        self.model.assert_not_awaited()

    async def test_candidate_cap_asks_specifics_without_truncating_to_a_selection(self):
        first = await self.send("시험성분 먹나요?")
        self.assertIn("11개", first.json()["content"])
        self.assertIn("8개를 넘어", first.json()["content"])
        self.assertNotIn("1. ", first.json()["content"])
        invalid = await self.send("1")
        self.assertIn("선택을 확정하지 못했습니다", invalid.json()["content"])
        await self.send("가상정10")
        self.rag.assert_awaited_once_with("시험성분 먹나요?", [self.index.products["10"]])

    async def test_model_failure_keeps_previous_pending_and_no_half_turn(self):
        await self.send("가상약 효능?")
        before = copy.deepcopy(self.state)
        self.model.side_effect = HTTPException(status_code=502, detail="AI 실패")
        response = await self.send("2")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.state, before)

    async def test_empty_evidence_never_calls_model_and_is_not_safe_claim(self):
        self.rag.return_value = {"chunks": []}
        response = await self.send("가상정1")
        self.assertEqual(response.status_code, 201)
        self.assertIn("안전하다고 판단하지 않습니다", response.json()["content"])
        self.model.assert_not_awaited()

    async def test_revision_conflict_keeps_original_state_and_messages(self):
        await self.send("가상약 효능?")
        before = copy.deepcopy(self.state["pending"])
        self.state["conflict"] = True
        response = await self.send("1")
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("private", response.text)
        self.assertEqual(self.state["pending"], before)
        self.assertEqual(len(self.state["messages"]), 2)

    async def test_storage_failure_does_not_clear_pending_or_insert_half_turn(self):
        await self.send("가상약 효능?")
        before = copy.deepcopy(self.state["pending"])
        self.state["fail_save"] = True
        response = await self.send("1")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.state["pending"], before)
        self.assertEqual(len(self.state["messages"]), 2)

    async def test_foreign_session_rejected_before_identification_or_retrieval(self):
        self.state["hidden"] = True
        response = await self.send("가상정1")
        self.assertEqual(response.status_code, 404)
        self.rag.assert_not_awaited()
        self.assertFalse(self.state["rpc"])

    async def test_corrupt_pending_is_not_used_as_drug_identity_and_can_cancel(self):
        await self.send("가상약 효능?")
        self.state["pending"]["groups"][0]["candidate_codes"][0] = "3"
        response = await self.send("1")
        self.assertEqual(response.status_code, 409)
        self.rag.assert_not_awaited()
        cancelled = await self.send("취소")
        self.assertEqual(cancelled.status_code, 201)
        self.assertIsNone(self.state["pending"])

    def test_no_name_dispatch_keeps_old_flow(self):
        self.assertIsNone(prepare_identification("등록한 약을 확인해주세요", None))


class RealIndexClarificationTests(unittest.TestCase):
    """Exercise the extractor/clarifier contract with SQLite, not FakeIndex."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        source = Path(self.tmp.name) / "checkpoint.sqlite3"
        output = Path(self.tmp.name) / "products.sqlite3"
        checkpoint(source)
        build_index(source, output)
        self.index = ProductIdentityIndex(output)
        for target, value in (("get_identity_index", self.index),
                              ("identify_drug_mentions", self.index.identify)):
            patcher = patch(f"app.services.chat_identification.{target}",
                            **({"return_value": value} if target == "get_identity_index"
                               else {"side_effect": value}))
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_strength_reply_preserves_forms_until_disambiguated(self):
        _answer, pending, products, _question = prepare_identification("타이레놀 효능", None)
        self.assertFalse(products)
        answer, pending, products, original = prepare_identification("500 mg", pending)
        self.assertIn("제품을 확인해주세요", answer)
        self.assertFalse(products)
        self.assertEqual(pending["groups"][0]["candidate_codes"], ["100", "110"])
        answer, remaining, products, original = prepare_identification("정", pending)
        self.assertIsNone(answer)
        self.assertIsNone(remaining)
        self.assertEqual([product["product_code"] for product in products], ["100"])
        self.assertEqual(original, "타이레놀 효능")

    def test_unknown_or_wrong_strength_is_not_replaced_with_similar_drug(self):
        for question in ("아직없는정?", "부루펜 500 mg 효능", "자렐토정25밀리그램 효능"):
            with self.subTest(question=question):
                answer, pending, products, _original = prepare_identification(question, None)
                self.assertIn("확인된 제품을 찾지 못했습니다", answer)
                self.assertIsNone(pending)
                self.assertFalse(products)

    def test_unknown_joined_partner_prevents_partial_answer(self):
        answer, pending, products, _question = prepare_identification("부루펜과없는약 효능", None)
        self.assertIn("확인된 제품을 찾지 못했습니다", answer)
        self.assertIsNone(pending)
        self.assertFalse(products)


if __name__ == "__main__":
    unittest.main()
