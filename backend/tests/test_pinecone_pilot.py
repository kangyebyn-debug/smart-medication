import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.services.pinecone_pilot import (
    API_VERSION,
    DIMENSION,
    INDEX_NAME,
    NAMESPACE,
    PineconePilot,
    PineconePilotError,
)


AsyncClient = httpx.AsyncClient
HOST = "smart-medication-drugs-pilot-test.svc.aped-4627-b74a.pinecone.io"
KEY = "pinecone-test-key-not-real"


def description(*, ready=True, **changes):
    payload = {
        "name": INDEX_NAME, "dimension": DIMENSION, "metric": "cosine",
        "vector_type": "dense", "host": HOST,
        "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}},
        "status": {"ready": ready, "state": "Ready" if ready else "Initializing"},
    }
    payload.update(changes)
    return payload


def vector(**changes):
    result = {
        "id": "111-efficacy-1", "values": [0.5] * DIMENSION,
        "metadata": {
            "product_code": "111", "drug_name": "공공 시험 약", "chunk_type": "효능효과",
            "text": "공공 API에서 조회한 설명", "source": "https://apis.data.go.kr/test",
        },
    }
    result.update(changes)
    return result


class PineconePilotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        key_patch = patch("app.services.pinecone_pilot.PINECONE_API_KEY", KEY)
        key_patch.start()
        self.addCleanup(key_patch.stop)

    def transport(self, upstream):
        def make_client(**kwargs):
            self.assertEqual(kwargs, {"timeout": 30, "follow_redirects": False})
            return AsyncClient(transport=httpx.MockTransport(upstream), **kwargs)

        return patch("app.services.pinecone_pilot.httpx.AsyncClient", side_effect=make_client)

    def assert_safe(self, error):
        self.assertNotIn(KEY, str(error))
        self.assertNotIn("private provider detail", str(error))

    async def test_existing_matching_index_is_reused_without_any_write(self):
        requests = []

        def upstream(request):
            requests.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url), f"https://api.pinecone.io/indexes/{INDEX_NAME}")
            self.assertEqual(request.headers["Api-Key"], KEY)
            self.assertEqual(request.headers["X-Pinecone-Api-Version"], API_VERSION)
            self.assertNotIn(KEY, str(request.url))
            self.assertEqual(request.url.query, b"")
            return httpx.Response(200, json=description())

        with self.transport(upstream):
            async with PineconePilot() as client:
                result = await client.ensure_index()
                self.assertEqual(result, description())
                self.assertEqual(client.host, f"https://{HOST}")
                self.assertEqual(await client.describe_index(), result)
        self.assertEqual(len(requests), 2)

    async def test_missing_index_is_created_with_fixed_starter_configuration(self):
        requests = []

        def upstream(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(404, json={"message": "not found"})
            self.assertEqual(str(request.url), "https://api.pinecone.io/indexes")
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.content), {
                "name": INDEX_NAME, "vector_type": "dense", "dimension": 768,
                "metric": "cosine", "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}},
            })
            return httpx.Response(201, json=description())

        with self.transport(upstream):
            async with PineconePilot() as client:
                await client.ensure_index()
        self.assertEqual(len(requests), 2)

    async def test_polling_waits_for_ready_before_data_plane_requests(self):
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(200, json=description(ready=len(requests) >= 3))

        with self.transport(upstream), patch("app.services.pinecone_pilot.asyncio.sleep", new_callable=AsyncMock) as sleep:
            async with PineconePilot(poll_interval=0.5) as client:
                await client.ensure_index()
                self.assertEqual(client.host, f"https://{HOST}")
            self.assertEqual(sleep.await_count, 2)
            sleep.assert_awaited_with(0.5)
        self.assertEqual(len(requests), 3)

    async def test_polling_is_bounded_and_does_not_upsert_while_not_ready(self):
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(200, json=description(ready=False))

        with self.transport(upstream), patch("app.services.pinecone_pilot.asyncio.sleep", new_callable=AsyncMock):
            async with PineconePilot(ready_attempts=3) as client:
                with self.assertRaisesRegex(PineconePilotError, "polling limit"):
                    await client.ensure_index()
                self.assertIsNone(client.host)
                with self.assertRaises(PineconePilotError):
                    await client.upsert([vector()])
        self.assertEqual(len(requests), 3)

    async def test_create_conflict_rechecks_and_reuses_only_matching_index(self):
        requests = []

        def upstream(request):
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(404)
            if len(requests) == 2:
                return httpx.Response(409)
            return httpx.Response(200, json=description())

        with self.transport(upstream):
            async with PineconePilot() as client:
                await client.ensure_index()
        self.assertEqual([request.method for request in requests], ["GET", "POST", "GET"])

    async def test_different_existing_configuration_is_never_overwritten(self):
        changed = [
            {"name": "other"}, {"dimension": 1536}, {"metric": "dotproduct"},
            {"vector_type": "sparse"}, {"embed": {"model": "other"}},
            {"spec": {"pod": {"environment": "test"}}},
            {"spec": {"serverless": {"cloud": "gcp", "region": "us-east-1"}}},
            {"spec": {"serverless": {"cloud": "aws", "region": "us-west-2"}}},
            {"spec": {"serverless": {"cloud": "aws", "region": "us-east-1", "read_capacity": {"mode": "Dedicated"}}}},
        ]
        for change in changed:
            with self.subTest(change=change):
                requests = []

                def upstream(request):
                    requests.append(request)
                    return httpx.Response(200, json=description(**change))

                with self.transport(upstream):
                    async with PineconePilot() as client:
                        with self.assertRaisesRegex(PineconePilotError, "does not match"):
                            await client.ensure_index()
                self.assertEqual([request.method for request in requests], ["GET"])

    async def test_untrusted_data_hosts_are_rejected_before_sending_credentials(self):
        hosts = [
            "http://" + HOST, "https://attacker.example", "https://" + HOST + ".attacker.example",
            "https://user:password@" + HOST, "https://" + HOST + ":8443",
            HOST + "/arbitrary/path", HOST + "?secret=1", HOST + "#fragment",
            "localhost", "127.0.0.1", "https://api.pinecone.io", None, "", " " + HOST,
        ]
        for host in hosts:
            with self.subTest(host=host):
                requests = []

                def upstream(request):
                    requests.append(request)
                    return httpx.Response(200, json=description(host=host))

                with self.transport(upstream):
                    async with PineconePilot() as client:
                        with self.assertRaisesRegex(PineconePilotError, "host is invalid"):
                            await client.ensure_index()
                self.assertEqual(len(requests), 1)

    async def test_https_host_is_normalized(self):
        with self.transport(lambda _request: httpx.Response(200, json=description(host=f"https://{HOST}/"))):
            async with PineconePilot() as client:
                await client.ensure_index()
                self.assertEqual(client.host, f"https://{HOST}")

    async def test_upsert_sends_public_vectors_and_fixed_namespace(self):
        requests = []

        def upstream(request):
            requests.append(request)
            if request.method == "GET":
                return httpx.Response(200, json=description())
            self.assertEqual(str(request.url), f"https://{HOST}/vectors/upsert")
            self.assertEqual(request.headers["Api-Key"], KEY)
            self.assertEqual(request.headers["X-Pinecone-Api-Version"], API_VERSION)
            self.assertEqual(json.loads(request.content), {"vectors": [vector()], "namespace": NAMESPACE})
            return httpx.Response(200, json={"upsertedCount": 1})

        with self.transport(upstream):
            async with PineconePilot() as client:
                await client.ensure_index()
                self.assertEqual(await client.upsert([vector()]), {"upsertedCount": 1})
        self.assertEqual(len(requests), 2)

    async def test_stats_are_preserved_and_zero_fullness_is_not_reported_as_storage_bytes(self):
        stats = {
            "namespaces": {NAMESPACE: {"vectorCount": 25}}, "totalVectorCount": 25,
            "dimension": 768, "indexFullness": 0, "storageFullness": 0,
        }

        def upstream(request):
            if request.method == "GET":
                return httpx.Response(200, json=description())
            self.assertEqual(str(request.url), f"https://{HOST}/describe_index_stats")
            self.assertEqual(json.loads(request.content), {})
            return httpx.Response(200, json=stats)

        with self.transport(upstream):
            async with PineconePilot() as client:
                await client.ensure_index()
                self.assertEqual(await client.describe_stats(), stats)

    async def test_invalid_vectors_and_metadata_fail_before_any_network_request(self):
        invalid = [None, [], [vector()] * 1001, [vector(), vector()], [{}]]
        for values in ([0.1] * 767, [0] * 768, [True] * 768, [float("nan")] * 768,
                       [float("inf")] * 768, [10 ** 1000] * 768, ["0.1"] * 768):
            invalid.append([vector(values=values)])
        for record_id in (None, "", " " , "a" * 513):
            invalid.append([vector(id=record_id)])
        for metadata in (None, {}, {**vector()["metadata"], "user_id": "private"},
                         {**vector()["metadata"], "text": " "},
                         {**vector()["metadata"], "chunk_type": "unknown"},
                         {**vector()["metadata"], "text": ["not a string"]},
                         {**vector()["metadata"], "text": "a" * 40_001}):
            invalid.append([vector(metadata=metadata)])
        invalid.append([vector(extra="unknown")])
        with self.transport(lambda _request: self.fail("No request is permitted")):
            async with PineconePilot() as client:
                for vectors in invalid:
                    with self.subTest(vectors_type=type(vectors).__name__):
                        with self.assertRaises(ValueError):
                            await client.upsert(vectors)

    async def test_upsert_batch_byte_limit_is_checked_before_network(self):
        vectors = [vector(id=str(i), metadata={**vector()["metadata"], "text": "a" * 30_000}) for i in range(70)]
        with self.transport(lambda _request: self.fail("No request is permitted")):
            async with PineconePilot() as client:
                with self.assertRaisesRegex(ValueError, "2 MB"):
                    await client.upsert(vectors)

    async def test_partial_and_malformed_upsert_counts_are_rejected(self):
        for count in (None, 0, 2, True, "1"):
            with self.subTest(count=count):
                def upstream(request):
                    return httpx.Response(200, json=description() if request.method == "GET" else {"upsertedCount": count})

                with self.transport(upstream):
                    async with PineconePilot() as client:
                        await client.ensure_index()
                        with self.assertRaisesRegex(PineconePilotError, "count did not match"):
                            await client.upsert([vector()])

    async def test_429_exposes_safe_status_and_retry_after_without_automatic_retry(self):
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "2.5"}, json={"error": "private provider detail " + KEY})

        with self.transport(upstream):
            async with PineconePilot() as client:
                with self.assertRaises(PineconePilotError) as caught:
                    await client.ensure_index()
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.retry_after, "2.5")
        self.assert_safe(caught.exception)
        self.assertEqual(len(requests), 1)

    async def test_non_numeric_retry_after_and_provider_error_bodies_are_not_exposed(self):
        for status in (301, 401, 403, 500):
            with self.subTest(status=status):
                with self.transport(lambda _request: httpx.Response(
                    status, headers={"Retry-After": KEY, "Location": "https://attacker.example"},
                    json={"error": "private provider detail " + KEY},
                )):
                    async with PineconePilot() as client:
                        with self.assertRaises(PineconePilotError) as caught:
                            await client.ensure_index()
                self.assertEqual(caught.exception.status_code, status)
                self.assertIsNone(caught.exception.retry_after)
                self.assert_safe(caught.exception)

    async def test_redirects_are_not_followed(self):
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(307, headers={"location": "https://attacker.example"})

        with self.transport(upstream):
            async with PineconePilot() as client:
                with self.assertRaises(PineconePilotError):
                    await client.ensure_index()
        self.assertEqual(len(requests), 1)

    async def test_transport_failure_omits_provider_details(self):
        def upstream(request):
            raise httpx.ConnectError("private provider detail " + KEY, request=request)

        with self.transport(upstream):
            async with PineconePilot() as client:
                with self.assertRaises(PineconePilotError) as caught:
                    await client.ensure_index()
        self.assertIsNone(caught.exception.status_code)
        self.assert_safe(caught.exception)

    async def test_invalid_json_and_non_object_response_are_rejected(self):
        for response in (httpx.Response(200, content="invalid"), httpx.Response(200, json=[])):
            with self.subTest(response=response):
                with self.transport(lambda _request: response):
                    async with PineconePilot() as client:
                        with self.assertRaises(PineconePilotError):
                            await client.ensure_index()

    async def test_invalid_index_status_is_rejected(self):
        for status in (None, {}, {"ready": "true"}, {"ready": 1}):
            with self.subTest(status=status):
                with self.transport(lambda _request: httpx.Response(200, json=description(status=status))):
                    async with PineconePilot() as client:
                        with self.assertRaisesRegex(PineconePilotError, "status is invalid"):
                            await client.ensure_index()

    async def test_key_is_required_before_client_is_constructed(self):
        with patch("app.services.pinecone_pilot.PINECONE_API_KEY", " "), patch("app.services.pinecone_pilot.httpx.AsyncClient") as factory:
            with self.assertRaises(PineconePilotError):
                async with PineconePilot():
                    self.fail("Missing key must fail before opening a context")
            factory.assert_not_called()

    async def test_data_operations_require_successful_ensure_and_open_context(self):
        with self.transport(lambda _request: self.fail("No request is permitted")):
            async with PineconePilot() as client:
                for operation in (client.upsert([vector()]), client.describe_stats()):
                    with self.assertRaisesRegex(PineconePilotError, "Call ensure_index"):
                        await operation
            with self.assertRaisesRegex(PineconePilotError, "async context"):
                await client.describe_index()

    async def test_client_closes_on_error_and_clears_host_when_reopened(self):
        with self.transport(lambda _request: httpx.Response(200, json=description())):
            client = PineconePilot()
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                async with client:
                    opened = client._client
                    await client.ensure_index()
                    raise RuntimeError("test failure")
            self.assertTrue(opened.is_closed)
            self.assertIsNone(client._client)
            async with client:
                self.assertIsNone(client.host)

    def test_polling_options_are_bounded(self):
        for kwargs in ({"ready_attempts": 0}, {"ready_attempts": 121}, {"ready_attempts": True},
                       {"poll_interval": -1}, {"poll_interval": 11}, {"poll_interval": True},
                       {"poll_interval": float("nan")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                PineconePilot(**kwargs)


if __name__ == "__main__":
    unittest.main()
