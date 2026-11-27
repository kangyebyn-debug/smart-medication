import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from app.services.embeddings import EmbeddingError
from app.services.public_api import DURResponseError
from scripts.run_embedding_pilot import PilotRun, fingerprint, logical_size_estimate, parse_args


def chunk(code="001"):
    text = f"공공 API 가상 시험문장 {code}"
    return {"id": f"{code}-efficacy-1", "text": text, "metadata": {
        "product_code": code, "drug_name": "가상약", "chunk_type": "효능효과",
        "text": text, "source": "https://apis.data.go.kr/example",
    }}


class PilotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.options = argparse.Namespace(products=2, batch_size=2, concurrency=2,
                                          request_pause=0, max_retries=1)
        self.runner = PilotRun(self.options, Path(self.directory.name))
        self.runner.log = lambda _message: None

    def test_estimate_is_explicitly_not_server_measured_storage(self):
        record = {"id": "품목-1", "values": [0.1] * 768, "metadata": {"text": "공공자료"}}
        result = logical_size_estimate([record])
        self.assertTrue(result["estimate_only"])
        self.assertEqual(result["dense_float32_bytes"], 3072)
        self.assertEqual(result["id_utf8_bytes"], len("품목-1".encode("utf-8")))
        self.assertEqual(result["estimated_logical_bytes"], sum(result[key] for key in (
            "dense_float32_bytes", "id_utf8_bytes", "metadata_json_utf8_bytes",
        )))

    def test_fingerprint_includes_metadata_and_original_text(self):
        first = chunk()
        self.assertEqual(fingerprint(first), fingerprint(dict(reversed(list(first.items())))))
        second = chunk()
        second["text"] += "변경"
        self.assertNotEqual(fingerprint(first), fingerprint(second))

    def test_rejects_full_ingestion_or_unbounded_options(self):
        for argv in (("--products", "1001"), ("--concurrency", "9"),
                     ("--batch-size", "101"), ("--max-retries", "9")):
            with self.subTest(argv=argv), patch("sys.stderr"), self.assertRaises(SystemExit):
                parse_args(argv)

    async def test_rate_limit_retry_is_bounded_and_measured(self):
        operation = AsyncMock(side_effect=[EmbeddingError(status_code=429, retry_after=3), "ok"])
        with patch("scripts.run_embedding_pilot.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await self.runner.retry("gemini", operation)
        self.assertEqual(result, "ok")
        self.assertEqual(operation.await_count, 2)
        sleep.assert_awaited_once_with(3)
        self.assertEqual(self.runner.report["gemini_requests"], 2)
        self.assertEqual(self.runner.report["rate_limit_events"][0]["status"], 429)

    async def test_permanent_provider_error_is_not_retried(self):
        operation = AsyncMock(side_effect=EmbeddingError(status_code=403))
        with self.assertRaises(EmbeddingError):
            await self.runner.retry("gemini", operation)
        self.assertEqual(operation.await_count, 1)
        self.assertEqual(self.runner.report["retry_events"], [])

    async def test_exhausted_rate_limit_propagates_instead_of_silent_success(self):
        operation = AsyncMock(side_effect=EmbeddingError(status_code=429))
        with patch("scripts.run_embedding_pilot.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaises(EmbeddingError):
                await self.runner.retry("gemini", operation)
        self.assertEqual(operation.await_count, 2)

    async def test_long_retry_after_is_not_silently_shortened(self):
        operation = AsyncMock(side_effect=[EmbeddingError(status_code=429, retry_after=125), "ok"])
        with patch("scripts.run_embedding_pilot.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertEqual(await self.runner.retry("gemini", operation), "ok")
        self.assertEqual([item.args[0] for item in sleep.await_args_list], [60, 60, 5])

    async def test_collects_exact_product_count_and_reuses_checkpoint(self):
        products = [{"itemSeq": "001"}, {"itemSeq": "002"}]
        with (
            patch("scripts.run_embedding_pilot.collect_pilot_products", new_callable=AsyncMock,
                  return_value=products) as collect,
            patch("scripts.run_embedding_pilot.build_product_chunks", new_callable=AsyncMock,
                  side_effect=[[chunk("001")], [chunk("002")]]) as build,
        ):
            first = await self.runner.collect_chunks()
            second = await self.runner.collect_chunks()
        self.assertEqual(first, second)
        self.assertEqual(collect.await_count, 1)
        self.assertEqual(build.await_count, 2)
        self.assertEqual(self.runner.report["collected_products"], 2)
        self.assertEqual(self.runner.report["chunk_types"], {"효능효과": 2})

    async def test_incomplete_public_dataset_is_not_reported_as_success(self):
        with patch("scripts.run_embedding_pilot.collect_pilot_products", new_callable=AsyncMock,
                   return_value=[{"itemSeq": "001"}]):
            with self.assertRaises(ValueError):
                await self.runner.collect_chunks()

    async def test_dur_failure_keeps_public_text_but_records_unverified_product(self):
        with (
            patch("scripts.run_embedding_pilot.collect_pilot_products", new_callable=AsyncMock,
                  return_value=[{"itemSeq": "001"}, {"itemSeq": "002"}]),
            patch("scripts.run_embedding_pilot.build_product_chunks", new_callable=AsyncMock,
                  side_effect=[DURResponseError("Unsuccessful DUR response"), [chunk("002")]]),
            patch("scripts.run_embedding_pilot.build_public_chunks", return_value=[chunk("001")]) as public,
        ):
            chunks = await self.runner.collect_chunks()
        public.assert_called_once_with({"itemSeq": "001"})
        self.assertEqual(len(chunks), 2)
        self.assertEqual(self.runner.report["dur_checked_products"], 1)
        self.assertEqual(self.runner.report["dur_failed_products"], [{
            "product_code": "001", "error_type": "DURResponseError", "reason": "Unsuccessful DUR response",
        }])
        self.assertTrue(all(item["metadata"]["chunk_type"] != "병용금기" for item in chunks))

    async def test_resuming_reuses_embeddings_but_rechecks_upsert(self):
        pinecone = AsyncMock()
        pinecone.upsert.return_value = {"upsertedCount": 2}
        chunks = [chunk("001"), chunk("002")]
        with patch("scripts.run_embedding_pilot.embed_texts", new_callable=AsyncMock,
                   return_value=[[0.1] * 768, [0.2] * 768]) as embed:
            first = await self.runner.embed_and_upsert(pinecone, chunks)
            second = await self.runner.embed_and_upsert(pinecone, chunks)
        self.assertEqual(first, second)
        self.assertEqual(embed.await_count, 1)
        self.assertEqual(pinecone.upsert.await_count, 2)
        self.assertEqual(self.runner.report["reused_embeddings"], 2)

    async def test_failed_upsert_never_increments_written_count(self):
        pinecone = AsyncMock()
        pinecone.upsert.return_value = {"upsertedCount": 0}
        with patch("scripts.run_embedding_pilot.embed_texts", new_callable=AsyncMock,
                   return_value=[[0.1] * 768]):
            with self.assertRaises(ValueError):
                await self.runner.embed_and_upsert(pinecone, [chunk()])
        self.assertEqual(self.runner.report["upserted_this_run"], 0)

    async def test_incomplete_temporary_checkpoint_is_not_read_as_valid_embeddings(self):
        directory = Path(self.directory.name) / "embedding-batches"
        directory.mkdir()
        (directory / "interrupted.json.tmp").write_text('[{"id":', encoding="utf-8")
        pinecone = AsyncMock()
        pinecone.upsert.return_value = {"upsertedCount": 1}
        with patch("scripts.run_embedding_pilot.embed_texts", new_callable=AsyncMock,
                   return_value=[[0.1] * 768]) as embed:
            vectors = await self.runner.embed_and_upsert(pinecone, [chunk()])
        self.assertEqual(len(vectors), 1)
        embed.assert_awaited_once()

    async def test_run_preserves_raw_stats_and_omits_keys(self):
        pinecone = AsyncMock()
        pinecone.ensure_index.return_value = {"spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}}}
        final_stats = {"totalVectorCount": 2, "indexFullness": 0,
                       "namespaces": {"public-drugs-pilot": {"vectorCount": 2}}}
        pinecone.describe_stats.side_effect = [{"totalVectorCount": 0}, final_stats]
        context = AsyncMock()
        context.__aenter__.return_value = pinecone
        records = [{"id": item["id"], "values": [0.1] * 768, "metadata": item["metadata"]}
                   for item in (chunk("001"), chunk("002"))]
        with (
            patch("scripts.run_embedding_pilot.SERVICE_KEY", "secret-public"),
            patch("scripts.run_embedding_pilot.GEMINI_API_KEY", "secret-gemini"),
            patch("scripts.run_embedding_pilot.PINECONE_API_KEY", "secret-pinecone"),
            patch("scripts.run_embedding_pilot.PineconePilot", return_value=context),
            patch.object(self.runner, "collect_chunks", new_callable=AsyncMock, return_value=[chunk()]),
            patch.object(self.runner, "embed_and_upsert", new_callable=AsyncMock, return_value=records),
        ):
            report = await self.runner.run()
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["final_index_stats"], final_stats)
        self.assertEqual(report["namespace_vector_count"], 2)
        self.assertIsNone(report["server_reported_storage_bytes"])
        serialized = json.dumps(report)
        for secret in ("secret-public", "secret-gemini", "secret-pinecone"):
            self.assertNotIn(secret, serialized)

    async def test_missing_configuration_fails_before_external_calls(self):
        with patch("scripts.run_embedding_pilot.PINECONE_API_KEY", ""):
            with self.assertRaises(ValueError):
                await self.runner.run()
        self.assertEqual(self.runner.report["status"], "failed")
        self.assertEqual(self.runner.report["error"]["type"], "ValueError")


if __name__ == "__main__":
    unittest.main()
