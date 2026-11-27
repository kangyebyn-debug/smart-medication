"""Offline contract tests for full public-catalog page reading."""

import unittest
from unittest.mock import patch

import httpx

from app.services.public_ingest import (
    PublicIngestError,
    SOURCE_SPECS,
    fetch_page,
)


def json_page(items, *, total=1, page=1, size=100, code="00", wrapped=False):
    payload = {
        "header": {"resultCode": code},
        "body": {
            "totalCount": total, "pageNo": page, "numOfRows": size,
            "items": items,
        },
    }
    return {"response": payload} if wrapped else payload


def xml_page(items, *, total=1, page=1, size=100, code="00"):
    rows = "".join(
        "<item>" + "".join(f"<{key}>{value}</{key}>" for key, value in item.items()) + "</item>"
        for item in items
    )
    return (
        f"<response><header><resultCode>{code}</resultCode></header><body>"
        f"<numOfRows>{size}</numOfRows><pageNo>{page}</pageNo>"
        f"<totalCount>{total}</totalCount><items>{rows}</items>"
        "</body></response>"
    )


class PublicIngestPageTests(unittest.IsolatedAsyncioTestCase):
    async def read(self, source, response, *, page=1, size=100):
        def respond(request):
            self.assertEqual(f"{request.url.scheme}://{request.url.host}{request.url.path}",
                             SOURCE_SPECS[source]["url"])
            self.assertEqual(request.url.params["pageNo"], str(page))
            self.assertEqual(request.url.params["numOfRows"], str(size))
            self.assertEqual(request.url.params["type"], SOURCE_SPECS[source]["format"])
            self.assertEqual(request.url.params["serviceKey"], "test-secret")
            self.assertNotIn("itemSeq", request.url.params)
            self.assertNotIn("itemName", request.url.params)
            self.assertNotIn("item_seq", request.url.params)
            return response

        with patch("app.services.public_ingest.config.SERVICE_KEY", "test-secret"):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await fetch_page(client, source, page, size)

    async def test_exact_four_approved_sources_and_code_fields(self):
        self.assertEqual(set(SOURCE_SPECS), {"easy", "dur_products", "permit", "interactions"})
        self.assertEqual([SOURCE_SPECS[name]["code_field"] for name in SOURCE_SPECS],
                         ["itemSeq", "ITEM_SEQ", "ITEM_SEQ", "ITEM_SEQ"])
        for name, endpoint in (
            ("easy", "/getDrbEasyDrugList"),
            ("dur_products", "/getDurPrdlstInfoList03"),
            ("permit", "/getDrugPrdtPrmsnDtlInq08"),
            ("interactions", "/getUsjntTabooInfoList03"),
        ):
            self.assertTrue(SOURCE_SPECS[name]["url"].endswith(endpoint))

    async def test_json_direct_wrapped_and_singleton_items(self):
        for source, code_field in (("easy", "itemSeq"), ("permit", "ITEM_SEQ")):
            item = {code_field: "12345", "ITEM_NAME": "가상약"}
            for wrapped in (False, True):
                response = httpx.Response(200, json=json_page(
                    {"item": item} if wrapped else [item], wrapped=wrapped,
                ))
                with self.subTest(source=source, wrapped=wrapped):
                    self.assertEqual(await self.read(source, response),
                                     {"total": 1, "page": 1, "size": 100, "items": [item]})

    async def test_xml_dur_product_and_interaction_pages(self):
        for source in ("dur_products", "interactions"):
            item = {"ITEM_SEQ": "12345", "PROHBT_CONTENT": "주의"}
            with self.subTest(source=source):
                result = await self.read(source, httpx.Response(200, text=xml_page([item])))
                self.assertEqual(result["items"], [item])
                self.assertEqual((result["total"], result["page"], result["size"]), (1, 1, 100))

    async def test_only_expected_empty_pages_are_valid(self):
        for source, response in (
            ("easy", httpx.Response(200, json=json_page(None, total=0))),
            ("permit", httpx.Response(200, json=json_page([], total=0))),
            ("dur_products", httpx.Response(200, text=xml_page([], total=0))),
            ("interactions", httpx.Response(200, text=xml_page([], total=0))),
        ):
            with self.subTest(source=source):
                self.assertEqual((await self.read(source, response))["items"], [])
        with self.assertRaises(PublicIngestError):
            await self.read("easy", httpx.Response(200, json=json_page([], total=1)))
        with self.assertRaises(PublicIngestError):
            await self.read("dur_products", httpx.Response(200, text=xml_page([], total=1)))

    async def test_pagination_mismatch_or_incomplete_rows_fail(self):
        item = {"itemSeq": "12345"}
        for payload in (
            json_page([item], total=1, page=2),
            json_page([item], total=1, size=20),
            json_page([item], total=-1),
            json_page([item], total=True),
            json_page([item], total="oops"),
            json_page([], total=1),
            json_page([item, item], total=1),
            json_page(["not-an-object"], total=1),
        ):
            with self.subTest(payload=payload), self.assertRaises(PublicIngestError):
                await self.read("easy", httpx.Response(200, json=payload))
        for response in (
            xml_page([{"ITEM_SEQ": "1"}], total=1, page=2),
            xml_page([{"ITEM_SEQ": "1"}], total=1, size=20),
            xml_page([], total=1),
            xml_page([{"ITEM_SEQ": "1"}], total=-1),
        ):
            with self.subTest(response=response), self.assertRaises(PublicIngestError):
                await self.read("dur_products", httpx.Response(200, text=response))

    async def test_bad_envelope_and_result_code_never_become_empty_success(self):
        responses = (
            httpx.Response(200, text="not json"),
            httpx.Response(200, json={"response": []}),
            httpx.Response(200, json={"body": {"totalCount": 0}}),
            httpx.Response(200, json=json_page([], total=0, code="99")),
        )
        for response in responses:
            with self.subTest(response=response), self.assertRaises(PublicIngestError):
                await self.read("easy", response)
        for response in (
            "<not-response/>",
            "<response><header><resultCode>00</resultCode></header></response>",
            xml_page([], total=0, code="99"),
            "<!DOCTYPE response><response/>",
        ):
            with self.subTest(response=response), self.assertRaises(PublicIngestError):
                await self.read("interactions", httpx.Response(200, text=response))

    async def test_quota_codes_are_fatal(self):
        for source in ("easy", "interactions"):
            for code in ("20", "22"):
                response = (httpx.Response(200, json=json_page([], total=0, code=code))
                            if source == "easy" else
                            httpx.Response(200, text=xml_page([], total=0, code=code)))
                with self.subTest(source=source, code=code), self.assertRaises(PublicIngestError) as raised:
                    await self.read(source, response)
                self.assertTrue(raised.exception.fatal)

    async def test_header_only_access_denial_is_fatal_without_body(self):
        for source, response in (
            ("easy", httpx.Response(200, json={"response": {"header": {"resultCode": "22"}}})),
            ("permit", httpx.Response(200, json={"header": {"resultCode": "20"}})),
            ("dur_products", httpx.Response(200, text=(
                "<response><header><resultCode>22</resultCode></header></response>"
            ))),
            ("interactions", httpx.Response(200, text=(
                "<response><header><resultCode>20</resultCode></header></response>"
            ))),
        ):
            with self.subTest(source=source), self.assertRaises(PublicIngestError) as raised:
                await self.read(source, response)
            self.assertTrue(raised.exception.fatal)
            self.assertIsNone(raised.exception.status_code)

    async def test_http_and_transport_errors_are_sanitized(self):
        response = httpx.Response(429, json={"secret": "do-not-log"},
                                  headers={"Retry-After": "61"})
        with self.assertRaises(PublicIngestError) as raised:
            await self.read("permit", response)
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.retry_after, 61)
        self.assertNotIn("test-secret", str(raised.exception))
        self.assertNotIn("do-not-log", str(raised.exception))

        def fail(_request):
            raise httpx.ConnectError("secret transport detail")
        with patch("app.services.public_ingest.config.SERVICE_KEY", "test-secret"):
            async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
                with self.assertRaises(PublicIngestError) as raised:
                    await fetch_page(client, "easy", 1)
        self.assertIsNone(raised.exception.status_code)
        self.assertNotIn("secret", str(raised.exception))

    async def test_bad_input_or_missing_key_does_not_call_network(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _request: self.fail("unexpected network call"),
        )) as client:
            for source, page, size in (("other", 1, 100), ("easy", 0, 100),
                                       ("easy", True, 100), ("easy", 1, 101)):
                with self.subTest(source=source, page=page, size=size), self.assertRaises(ValueError):
                    await fetch_page(client, source, page, size)
            with patch("app.services.public_ingest.config.SERVICE_KEY", ""):
                with self.assertRaises(PublicIngestError):
                    await fetch_page(client, "easy", 1)


if __name__ == "__main__":
    unittest.main()
