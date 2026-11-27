import copy
import json
import unittest
from unittest.mock import AsyncMock, patch

from app.services.pinecone_full import (
    DIMENSION, INDEX_NAME, NAMESPACE, PineconeFull, PineconeFullError,
    upsert_body, validate_description,
)


def description():
    return {"name": INDEX_NAME, "dimension": DIMENSION, "metric": "cosine",
            "vector_type": "dense", "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}},
            "status": {"ready": True}, "host": "example.svc.us-east-1.pinecone.io"}


def vector():
    return {"id": "123-efficacy-hash", "values": [1.0] + [0.0]*1023,
            "metadata": {"product_code": "123", "drug_name": "가상약", "chunk_type": "효능효과",
                         "text": "공공 약품 시험문서", "source": "https://apis.data.go.kr/test"}}


class PineconeFullTests(unittest.IsolatedAsyncioTestCase):
    def test_dimension_namespace_and_metadata_are_not_pilot(self):
        payload = json.loads(upsert_body([vector()]))
        self.assertEqual(payload["namespace"], "public-drugs")
        self.assertEqual(len(payload["vectors"][0]["values"]), 1024)
        for changed in ([1.0]*768, [float("nan")]*1024, [0.0]*1024, [True]*1024):
            row = vector(); row["values"] = changed
            with self.assertRaises(ValueError):
                upsert_body([row])

    def test_index_config_mismatch_is_terminal(self):
        validate_description(description())
        for key, value in (("name", "smart-medication-drugs-pilot"), ("dimension", 768),
                           ("metric", "euclidean"), ("embed", {"model": "multilingual-e5-large"})):
            doc = description(); doc[key] = value
            with self.subTest(key=key), self.assertRaises(PineconeFullError) as error:
                validate_description(doc)
            self.assertTrue(error.exception.fatal)

    def test_rejects_duplicate_ids_bad_host_and_metadata_limit(self):
        with self.assertRaises(ValueError):
            upsert_body([vector(), vector()])
        row = vector(); row["metadata"]["text"] = "한"*14000
        with self.assertRaises(ValueError):
            upsert_body([row])
        doc = description(); doc["host"] = "evil.example"
        with self.assertRaises(PineconeFullError):
            validate_description(doc)

    async def test_existing_wrong_index_is_never_recreated(self):
        client = PineconeFull()
        client._request = AsyncMock(return_value={**description(), "dimension": 768})
        with self.assertRaises(PineconeFullError):
            await client.ensure_index()
        self.assertEqual(client._request.await_count, 1)
        self.assertEqual(client._request.await_args.args[0], "GET")

    async def test_missing_index_created_with_exact_contract(self):
        client = PineconeFull()
        client._request = AsyncMock(side_effect=[PineconeFullError("missing", status_code=404), description()])
        await client.ensure_index()
        call = client._request.await_args_list[1]
        body = json.loads(call.kwargs["body"])
        self.assertEqual(body["name"], INDEX_NAME)
        self.assertEqual(body["dimension"], 1024)
        self.assertEqual(body["spec"]["serverless"], {"cloud": "aws", "region": "us-east-1"})

    async def test_upsert_verifies_ack_and_stats_use_production_host(self):
        client = PineconeFull(); client.host = "https://example.svc.us-east-1.pinecone.io"
        client._request = AsyncMock(return_value={"upsertedCount": 0})
        with self.assertRaises(PineconeFullError):
            await client.upsert([vector()])
        client._request = AsyncMock(return_value={"totalVectorCount": 12})
        self.assertEqual((await client.describe_stats())["totalVectorCount"], 12)
        self.assertTrue(client._request.await_args.args[1].endswith("/describe_index_stats"))
