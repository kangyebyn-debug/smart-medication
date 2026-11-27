import unittest
from unittest.mock import AsyncMock, call, patch

import httpx

from app.services.pilot_dataset import (
    EASY_SOURCE,
    INTERACTION_SOURCE,
    MAX_CHUNK_CHARACTERS,
    build_public_chunks,
    build_product_chunks,
    collect_pilot_products,
)
from app.services.public_api import DURResponseError, get_easy_drug_page


class EasyDrugPageTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def payload(items, *, total=None, page=1, size=100):
        return {
            "header": {"resultCode": "00"},
            "body": {
                "items": items,
                "totalCount": len(items) if total is None else total,
                "numOfRows": size,
                "pageNo": page,
            },
        }

    async def request(self, payload):
        def respond(request):
            self.assertEqual(request.url.params["pageNo"], "1")
            self.assertEqual(request.url.params["numOfRows"], "100")
            self.assertNotIn("itemName", request.url.params)
            self.assertNotIn("itemSeq", request.url.params)
            return httpx.Response(200, json=payload)

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch("app.services.public_api.httpx.AsyncClient", return_value=client):
            return await get_easy_drug_page(1)

    async def test_reads_direct_and_wrapped_successful_public_pages(self):
        product = {"itemSeq": "12345", "itemName": "가상약정"}
        for payload in (
            self.payload([product]),
            {"response": self.payload({"item": product}, total=1)},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(await self.request(payload), [product])

    async def test_valid_empty_page_is_distinct_from_failure(self):
        for items in ([], None):
            self.assertEqual(await self.request(self.payload(items, total=0)), [])

    async def test_rejects_unsuccessful_missing_and_malformed_envelopes(self):
        for payload in (
            {"header": {"resultCode": "99"}, "body": {}},
            {"body": {}},
            {"header": {"resultCode": "00"}},
            {"response": []},
            [],
        ):
            with self.subTest(payload=payload), self.assertRaises(DURResponseError):
                await self.request(payload)

    async def test_rejects_wrong_pagination_and_incomplete_items(self):
        for payload in (
            self.payload([], total=1),
            self.payload(["wrong item"]),
            self.payload([], total=-1),
            self.payload([], page=2),
            self.payload([], size=20),
            self.payload([], total="not numeric"),
            self.payload([], total=True),
            self.payload([], total=0.1),
            self.payload([], page=1.1),
        ):
            with self.subTest(payload=payload), self.assertRaises(DURResponseError):
                await self.request(payload)

    async def test_http_errors_propagate_for_caller_retry(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(429, json={"message": "rate limited"}),
        ))
        with patch("app.services.public_api.httpx.AsyncClient", return_value=client):
            with self.assertRaises(httpx.HTTPStatusError) as error:
                await get_easy_drug_page(1)
        self.assertEqual(error.exception.response.status_code, 429)

    async def test_invalid_page_or_size_never_makes_request(self):
        for page, size in ((0, 100), (True, 100), (1, 101), (1, 0)):
            with self.subTest(page=page, size=size):
                with patch("app.services.public_api.httpx.AsyncClient") as client:
                    with self.assertRaises(ValueError):
                        await get_easy_drug_page(page, size)
                    client.assert_not_called()


class PilotCollectionTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def product(code, **fields):
        return {"itemSeq": str(code), "itemName": f"가상약{code}", **fields}

    async def test_collects_1000_distinct_products_in_public_pages(self):
        pages = [[self.product(page * 100 + item) for item in range(100)] for page in range(10)]
        with patch("app.services.pilot_dataset.get_easy_drug_page", new_callable=AsyncMock,
                   side_effect=pages) as public_page:
            products = await collect_pilot_products()
        self.assertEqual(len(products), 1000)
        self.assertEqual(len({row["itemSeq"] for row in products}), 1000)
        self.assertEqual(public_page.await_args_list, [call(page, size=100) for page in range(1, 11)])

    async def test_deduplicates_codes_but_never_invents_missing_products(self):
        products = [self.product(1), self.product(1), self.product(2)]
        with patch("app.services.pilot_dataset.get_easy_drug_page", new_callable=AsyncMock,
                   return_value=products) as public_page:
            collected = await collect_pilot_products()
        self.assertEqual(collected, [self.product(1), self.product(2)])
        public_page.assert_awaited_once_with(1, size=100)

    async def test_repeated_page_is_an_error_not_an_infinite_loop(self):
        products = [self.product(index) for index in range(100)]
        with patch("app.services.pilot_dataset.get_easy_drug_page", new_callable=AsyncMock,
                   return_value=products):
            with self.assertRaisesRegex(DURResponseError, "Repeated"):
                await collect_pilot_products()

    async def test_invalid_identity_and_upstream_failure_propagate(self):
        for rows in ([{}], [{"itemSeq": "1", "itemName": " "}]):
            with patch("app.services.pilot_dataset.get_easy_drug_page", new_callable=AsyncMock,
                       return_value=rows):
                with self.assertRaises(DURResponseError):
                    await collect_pilot_products()
        with patch("app.services.pilot_dataset.get_easy_drug_page", new_callable=AsyncMock,
                   side_effect=DURResponseError("public failure")):
            with self.assertRaisesRegex(DURResponseError, "public failure"):
                await collect_pilot_products()

    async def test_limit_cannot_expand_this_pilot_to_full_database(self):
        for limit in (0, 1001, True):
            with self.assertRaises(ValueError):
                await collect_pilot_products(limit)


class PilotChunkTests(unittest.IsolatedAsyncioTestCase):
    # Synthetic fixtures test projection only; they do not assert medical facts.
    product = {
        "itemSeq": "12345", "itemName": "가상약정",
        "efcyQesitm": "<p>효능 <b>원문</b> &amp; 설명</p>",
        "useMethodQesitm": "용법 원문",
        "atpnWarnQesitm": "경고 원문", "atpnQesitm": "주의 원문",
        "intrcQesitm": "e약은요 상호작용 원문", "seQesitm": "이상반응 원문",
        "depositMethodQesitm": "보관 원문",
        "private_not_needed": "must not be embedded",
    }

    @staticmethod
    def interaction(**fields):
        return {
            "ITEM_SEQ": "12345", "ITEM_NAME": "가상약정",
            "MIXTURE_ITEM_SEQ": "54321", "MIXTURE_ITEM_NAME": "가상상대약",
            "INGR_KOR_NAME": "가상성분A", "MIXTURE_INGR_KOR_NAME": "가상성분B",
            "PROHBT_CONTENT": "가상 금기사유 원문", **fields,
        }

    async def test_public_only_builder_never_calls_failed_dur_or_creates_contraindication(self):
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   side_effect=DURResponseError("official system error")) as dur:
            chunks = build_public_chunks(self.product)
        dur.assert_not_called()
        self.assertEqual([chunk["metadata"]["chunk_type"] for chunk in chunks],
                         ["효능효과", "용법용량", "주의사항"])
        self.assertTrue(all(chunk["metadata"]["source"] == EASY_SOURCE for chunk in chunks))
        self.assertIn("e약은요 상호작용 원문", chunks[2]["text"])
        self.assertNotIn("정보 유형: 병용금기", str(chunks))

    async def test_dur_failure_stays_an_error_until_caller_explicitly_selects_public_only(self):
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   side_effect=DURResponseError("official system error")) as dur:
            with self.assertRaises(DURResponseError):
                await build_product_chunks(self.product)
            public_only = build_public_chunks(self.product)
        dur.assert_awaited_once_with("가상약정", page=1, size=100)
        self.assertEqual(len(public_only), 3)
        self.assertNotIn("안전", str(public_only))

    async def test_projects_only_public_fields_with_exact_dur_identity_and_sources(self):
        rows = [self.interaction(), self.interaction(ITEM_SEQ="99999", PROHBT_CONTENT="다른 품목 사유")]
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   return_value=rows) as dur:
            chunks = await build_product_chunks(self.product)
        dur.assert_awaited_once_with("가상약정", page=1, size=100)
        self.assertEqual([chunk["metadata"]["chunk_type"] for chunk in chunks],
                         ["효능효과", "용법용량", "주의사항", "병용금기"])
        self.assertEqual([chunk["id"] for chunk in chunks],
                         ["12345-efficacy-1", "12345-usage-1", "12345-warnings-1", "12345-interaction-1"])
        self.assertIn("효능 원문 & 설명", chunks[0]["text"])
        self.assertIn("e약은요 상호작용 원문", chunks[2]["text"])
        for value in ("경고 원문", "주의 원문", "이상반응 원문", "보관 원문"):
            self.assertIn(value, chunks[2]["text"])
        interaction = chunks[3]
        for value in ("54321", "가상상대약", "가상성분A", "가상성분B", "가상 금기사유 원문"):
            self.assertIn(value, interaction["text"])
        self.assertNotIn("다른 품목 사유", str(chunks))
        self.assertNotIn("must not be embedded", str(chunks))
        for index, chunk in enumerate(chunks):
            self.assertLessEqual(len(chunk["text"]), MAX_CHUNK_CHARACTERS)
            self.assertEqual(set(chunk), {"id", "text", "metadata"})
            self.assertEqual(set(chunk["metadata"]), {"product_code", "drug_name", "chunk_type", "text", "source"})
            self.assertEqual(chunk["metadata"]["text"], chunk["text"])
            self.assertEqual(chunk["metadata"]["source"], INTERACTION_SOURCE if index == 3 else EASY_SOURCE)

    async def test_empty_official_text_is_skipped_and_empty_dur_never_becomes_safety(self):
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   return_value=[]):
            chunks = await build_product_chunks({"itemSeq": "12345", "itemName": "가상약정"})
        self.assertEqual(chunks, [])

    async def test_e_drug_interaction_text_is_caution_not_dur_contraindication(self):
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   return_value=[]):
            chunks = await build_product_chunks({
                "itemSeq": "12345", "itemName": "가상약정", "intrcQesitm": "상호작용 원문",
            })
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["metadata"]["chunk_type"], "주의사항")

    async def test_long_text_keeps_every_source_character_with_bounded_stable_chunks(self):
        original = "긴원문" * 1800
        product = {"itemSeq": "12345", "itemName": "가상약정", "efcyQesitm": original}
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   return_value=[]):
            first = await build_product_chunks(product)
            second = await build_product_chunks(product)
        self.assertEqual(first, second)
        self.assertGreater(len(first), 1)
        self.assertEqual("".join(chunk["text"].split("정보 유형: 효능효과\n", 1)[1] for chunk in first), original)
        self.assertTrue(all(len(chunk["text"]) <= MAX_CHUNK_CHARACTERS for chunk in first))

    async def test_long_reason_repeats_counterpart_context_in_every_part(self):
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   return_value=[self.interaction(PROHBT_CONTENT="가상사유" * 1000)]):
            chunks = await build_product_chunks({"itemSeq": "12345", "itemName": "가상약정"})
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertIn("가상상대약", chunk["text"])
            self.assertIn("가상성분A", chunk["text"])
            self.assertIn("가상성분B", chunk["text"])
            self.assertLessEqual(len(chunk["text"]), MAX_CHUNK_CHARACTERS)

    async def test_reads_every_dur_page_without_name_fallback(self):
        first = [self.interaction(ITEM_SEQ="99999", MIXTURE_ITEM_SEQ=str(index)) for index in range(100)]
        second = [self.interaction()]
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   side_effect=[first, second]) as dur:
            chunks = await build_product_chunks({"itemSeq": "12345", "itemName": "가상약정"})
        self.assertEqual(dur.await_args_list, [call("가상약정", page=1, size=100), call("가상약정", page=2, size=100)])
        self.assertEqual(len(chunks), 1)

    async def test_missing_reason_or_counterpart_is_not_unsupported_evidence(self):
        rows = [
            self.interaction(PROHBT_CONTENT=" "),
            self.interaction(MIXTURE_ITEM_NAME=None, MIXTURE_INGR_KOR_NAME=None),
            self.interaction(ITEM_SEQ=None),
        ]
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   return_value=rows):
            self.assertEqual(await build_product_chunks({"itemSeq": "12345", "itemName": "가상약정"}), [])

    async def test_malformed_or_failed_dur_response_never_returns_partial_product(self):
        for result in (None, ["wrong"], DURResponseError("official failure")):
            with self.subTest(result=result):
                with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                           **({"side_effect": result} if isinstance(result, Exception) else {"return_value": result})):
                    with self.assertRaises(DURResponseError):
                        await build_product_chunks(self.product)

    async def test_repeated_dur_page_stops_with_error(self):
        rows = [self.interaction() for _ in range(100)]
        with patch("app.services.pilot_dataset.get_interactions_by_item_name", new_callable=AsyncMock,
                   return_value=rows):
            with self.assertRaisesRegex(DURResponseError, "Repeated"):
                await build_product_chunks(self.product)


if __name__ == "__main__":
    unittest.main()
