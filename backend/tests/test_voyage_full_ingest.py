"""Offline runner contracts; no credentials, network, or production cache are used."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

import app


class SafeProviderError(Exception):
    def __init__(self, message="synthetic safe failure", *, status_code=None,
                 retry_after=None, billing=False, fatal=False):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.billing = billing
        self.fatal = fatal


class PublicError(SafeProviderError):
    pass


class VoyageError(SafeProviderError):
    pass


class PineconeError(SafeProviderError):
    pass


def load_offline_runner():
    """Stub only provider imports, so importing this test cannot load backend/.env."""
    config = types.ModuleType("app.config")
    public = types.ModuleType("app.services.public_ingest")
    public.PublicIngestError = PublicError
    public.SOURCE_SPECS = {
        "easy": {"code_field": "itemSeq"},
        "dur_products": {"code_field": "ITEM_SEQ"},
        "permit": {"code_field": "ITEM_SEQ"},
        "interactions": {"code_field": "ITEM_SEQ"},
    }
    public.fetch_page = AsyncMock()
    voyage = types.ModuleType("app.services.voyage_embeddings")
    voyage.VoyageError = VoyageError
    voyage.VoyageEmbeddings = Mock()
    pinecone = types.ModuleType("app.services.pinecone_full")
    pinecone.PineconeFullError = PineconeError
    pinecone.PineconeFull = Mock()
    tokenizer = types.ModuleType("app.services.voyage_tokenizer")
    tokenizer.SHA256 = "offline-test-pinned-tokenizer"
    tokenizer.VoyageTokenizer = types.SimpleNamespace(load=AsyncMock())
    modules = {module.__name__: module for module in (config, public, voyage, pinecone, tokenizer)}
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_voyage_full_ingest.py"
    spec = importlib.util.spec_from_file_location("_offline_voyage_full_ingest", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules), patch.object(app, "config", config, create=True):
        spec.loader.exec_module(module)
    return module


runner = load_offline_runner()


class FakeTokenizer:
    def count(self, text):
        return len(text.split())


def chunk(index):
    text = f"synthetic public document {index}"
    return {"id": f"123-efficacy-{index:03d}", "text": text,
            "metadata": {"product_code": "123", "drug_name": "가상약",
                         "chunk_type": "효능효과", "text": text, "source": "public-test"}}


def embedding(count):
    return {"vectors": [[1.0] + [0.0] * 1023 for _ in range(count)], "total_tokens": count * 11}


class FullIngestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.worker = runner.FullIngest(self.directory)
        self.worker.wait = AsyncMock()

    def tearDown(self):
        try:
            self.worker.checkpoint.close()
        finally:
            self.tmp.cleanup()

    def reopen(self):
        self.worker.checkpoint.close()
        self.worker = runner.FullIngest(self.directory)
        self.worker.wait = AsyncMock()

    def seed(self, count=1, *, embedded=False):
        cp = self.worker.checkpoint
        cp.save_page("easy", 1, {"items": [{"itemSeq": "123", "itemName": "가상약"}],
                                 "total": 1, "page": 1, "size": 100}, "itemSeq")
        cp.save_chunks("123", [chunk(i) for i in range(count)], FakeTokenizer())
        batch = cp.next_batch()
        if embedded:
            attempt = cp.begin_attempt(batch)
            cp.save_embedding(batch, attempt, embedding(count))
        return batch

    def events(self):
        path = self.directory / "events.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    async def test_billing_limit_and_nonretryable_errors_stop_without_retry(self):
        for failure in (VoyageError(status_code=403, billing=True),
                        VoyageError(status_code=429, billing=True),
                        PublicError(status_code=400, fatal=True)):
            with self.subTest(failure=failure):
                operation = AsyncMock(side_effect=failure)
                with self.assertRaises(type(failure)):
                    await self.worker.retry("provider", operation)
                self.assertEqual(operation.await_count, 1)
        self.worker.wait.assert_not_awaited()
        self.assertEqual(self.worker.checkpoint.counters()["retries"], 0)
        self.assertTrue(all(event["fatal"] for event in self.events()))

    async def test_429_backoff_is_bounded_counted_and_does_not_log_error_bodies(self):
        self.worker.max_retries = 2
        operation = AsyncMock(side_effect=VoyageError("DO_NOT_LOG_PROVIDER_BODY", status_code=429))
        with self.assertRaises(VoyageError):
            await self.worker.retry("embeddings", operation)
        self.assertEqual(operation.await_count, 3)
        self.assertEqual(self.worker.checkpoint.counters()["retries"], 2)
        self.assertEqual([call.args[0] for call in self.worker.wait.await_args_list], [61, 122])
        self.assertNotIn("DO_NOT_LOG_PROVIDER_BODY",
                         (self.directory / "events.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(sum(event["event"] == "request_error" for event in self.events()), 3)

    async def test_retry_after_is_respected_and_zero_retries_means_one_attempt(self):
        operation = AsyncMock(side_effect=[PublicError(status_code=503, retry_after=400), "ok"])
        self.assertEqual(await self.worker.retry("source", operation), "ok")
        self.worker.wait.assert_awaited_once_with(400)
        self.worker.max_retries = 0
        operation = AsyncMock(side_effect=PublicError(status_code=429))
        with self.assertRaises(PublicError):
            await self.worker.retry("source", operation)
        self.assertEqual(operation.await_count, 1)

    async def test_voyage_spacing_is_preserved_across_restart(self):
        now = [1000.0]
        self.worker.checkpoint.set("last_voyage_request", 1000.0)
        self.reopen()

        async def wait(seconds):
            now[0] += max(0, seconds)

        self.worker.wait = AsyncMock(side_effect=wait)
        calls = []

        async def operation():
            calls.append(now[0])
            self.worker.checkpoint.set("last_voyage_request", now[0])

        with patch.object(runner.time, "time", side_effect=lambda: now[0]):
            await self.worker.retry("voyage", operation, voyage=True)
            await self.worker.retry("voyage", operation, voyage=True)
        pause = self.worker.request_pause
        self.assertAlmostEqual(calls[0], 1000 + pause)
        self.assertAlmostEqual(calls[1], 1000 + 2 * pause)

    async def test_verified_paid_profile_is_pinned_and_below_documented_limits(self):
        self.assertEqual(self.worker.request_pause, 6.1)
        self.assertEqual(self.worker.checkpoint.config["request_pause"], 6.1)
        self.assertEqual(self.worker.checkpoint.config["batch_items"], 100)
        self.assertEqual(self.worker.checkpoint.config["batch_tokens"], 120000)
        self.assertLess(120000 * 60 / self.worker.request_pause, 8_000_000)
        self.assertLess(60 / self.worker.request_pause, 2000)
        self.assertEqual(self.worker.max_retries, 5)

    async def test_legacy_profile_keeps_61_second_fallback(self):
        self.worker.checkpoint.close()
        old_config = {**runner.CONFIG}
        old_config.pop("request_pause")
        with tempfile.TemporaryDirectory() as other:
            legacy = runner.FullIngest(Path(other), checkpoint_config=old_config)
            try:
                self.assertEqual(legacy.request_pause, 61)
            finally:
                legacy.checkpoint.close()

    async def test_embedded_unacknowledged_resume_never_calls_voyage_again(self):
        self.seed(count=2, embedded=True)
        self.reopen()
        voyage = types.SimpleNamespace(embed=AsyncMock(side_effect=AssertionError("unexpected API")))
        pinecone = types.SimpleNamespace(upsert=AsyncMock(return_value={"upsertedCount": 2}))
        await self.worker.embed_and_upsert(pinecone, voyage)
        voyage.embed.assert_not_awaited()
        self.assertEqual(pinecone.upsert.await_count, 1)
        self.assertEqual(self.worker.checkpoint.counters()["chunks_upserted"], 2)
        self.assertEqual(self.worker.checkpoint.counters()["embedding_attempts"], 1)

    async def test_partial_upsert_repeats_same_ids_and_values_but_not_embedding(self):
        self.seed(count=25)
        voyage = types.SimpleNamespace(embed=AsyncMock(return_value=embedding(25)))
        stored = {}
        calls = []

        async def first_upsert(records):
            calls.append(records)
            if len(calls) == 2:
                raise PineconeError(status_code=400, fatal=True)
            stored.update((record["id"], record) for record in records)

        with self.assertRaises(PineconeError):
            await self.worker.embed_and_upsert(types.SimpleNamespace(upsert=first_upsert), voyage)
        self.assertEqual(len(stored), 20)
        self.assertEqual(self.worker.checkpoint.counters()["chunks_upserted"], 0)
        self.reopen()

        async def resumed_upsert(records):
            calls.append(records)
            stored.update((record["id"], record) for record in records)

        await self.worker.embed_and_upsert(types.SimpleNamespace(upsert=resumed_upsert), voyage)
        self.assertEqual(voyage.embed.await_count, 1)
        self.assertEqual(calls[0], calls[2])
        self.assertEqual(len(stored), 25)
        self.assertEqual(self.worker.checkpoint.counters()["chunks_upserted"], 25)
        self.assertEqual(self.worker.checkpoint.counters()["confirmed_provider_tokens"], 275)

    async def test_three_uncertain_embedding_attempts_stop_before_another_request(self):
        batch = self.seed()
        for _ in range(3):
            attempt = self.worker.checkpoint.begin_attempt(batch)
            self.worker.checkpoint.failed_attempt(attempt, None)
        voyage = types.SimpleNamespace(embed=AsyncMock())
        pinecone = types.SimpleNamespace(upsert=AsyncMock())
        with self.assertRaisesRegex(ValueError, "uncertain embedding attempts"):
            await self.worker.embed_and_upsert(pinecone, voyage)
        voyage.embed.assert_not_awaited()
        pinecone.upsert.assert_not_awaited()

    async def test_transport_failures_in_one_run_also_respect_uncertain_attempt_cap(self):
        self.seed()
        voyage = types.SimpleNamespace(embed=AsyncMock(side_effect=VoyageError()))
        pinecone = types.SimpleNamespace(upsert=AsyncMock())
        with self.assertRaisesRegex(ValueError, "uncertain embedding attempts"):
            await self.worker.embed_and_upsert(pinecone, voyage)
        self.assertEqual(voyage.embed.await_count, 3)
        self.assertEqual(self.worker.checkpoint.counters()["uncertain_embedding_attempts"], 3)
        pinecone.upsert.assert_not_awaited()

    async def test_final_stats_mismatch_never_marks_run_completed(self):
        self.seed(count=2, embedded=True)
        pinecone = types.SimpleNamespace(describe_stats=AsyncMock(return_value={
            "namespaces": {runner.CONFIG["namespace"]: {"vector_count": 1}},
        }))
        with self.assertRaisesRegex(ValueError, "vector count"):
            await self.worker.finish(pinecone)
        self.assertEqual(pinecone.describe_stats.await_count, 12)
        self.assertEqual(self.worker.wait.await_count, 11)
        self.assertNotEqual(self.worker.status, "completed")
        self.assertIsNone(self.worker.checkpoint.get("final_stats"))

    async def test_finish_reports_estimate_separately_from_actual_billing_and_storage(self):
        batch = self.seed(count=2, embedded=True)
        self.worker.checkpoint.acknowledge(batch)
        pinecone = types.SimpleNamespace(describe_stats=AsyncMock(return_value={
            "namespaces": {runner.CONFIG["namespace"]: {"vectorCount": 2}},
        }))
        await self.worker.finish(pinecone)
        status = json.loads((self.directory / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "completed")
        self.assertIsNone(status["voyage_actual_billed_usd"])
        self.assertIsNone(status["pinecone_measured_storage_bytes"])
        estimate = self.worker.checkpoint.get("logical_storage_estimate")
        self.assertTrue(estimate["estimate_only"])
        self.assertTrue(estimate["not_physical_or_billed_storage"])
        self.assertEqual(estimate["float32_vector_bytes"], 2 * 1024 * 4)

    async def test_stop_marker_is_checked_before_retry_or_network(self):
        (self.directory / "STOP").touch()
        operation = AsyncMock()
        with self.assertRaises(runner.StopRequested):
            await self.worker.retry("source", operation)
        operation.assert_not_awaited()

    async def test_complete_source_snapshot_and_chunking_are_reused_on_restart(self):
        async def fetch(client, source, page):
            self.assertEqual(page, 1)
            items = []
            if source == "easy":
                items = [{"itemSeq": "123", "itemName": "가상약", "efcyQesitm": "가상 효능"}]
            elif source == "interactions":
                items = [{"ITEM_SEQ": "456", "ITEM_NAME": "상호작용전용약",
                          "MIXTURE_ITEM_SEQ": "789", "MIXTURE_ITEM_NAME": "상대약",
                          "INGR_KOR_NAME": "가상A", "MIXTURE_INGR_KOR_NAME": "가상B",
                          "PROHBT_CONTENT": "가상 사유"}]
            return {"items": items, "total": len(items), "page": page, "size": 100}

        with patch.object(runner, "fetch_page", AsyncMock(side_effect=fetch)) as public:
            await self.worker.collect()
            self.assertEqual(public.await_count, 4)
        self.worker.tokenizer = FakeTokenizer()
        await self.worker.chunk()
        self.assertEqual(self.worker.checkpoint.counters()["products"], 2)
        self.assertEqual(self.worker.checkpoint.counters()["chunks"], 2)
        coverage = self.worker.checkpoint.get("product_coverage")
        self.assertEqual(coverage["three_source_product_union"], 1)
        self.assertEqual(coverage["interaction_only_extra_targets"], 1)
        self.reopen()
        with patch.object(runner, "fetch_page", AsyncMock(side_effect=AssertionError("unexpected API"))) as public:
            await self.worker.collect()
            public.assert_not_awaited()
        self.worker.tokenizer = FakeTokenizer()
        await self.worker.chunk()
        self.assertEqual(self.worker.checkpoint.counters()["chunks"], 2)

    async def test_run_billing_failure_persists_failed_status_and_safe_reason(self):
        class Context:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, *args):
                return False

        pinecone = types.SimpleNamespace(ensure_index=AsyncMock())
        self.worker.collect = AsyncMock()
        self.worker.chunk = AsyncMock()
        self.worker.embed_and_upsert = AsyncMock(side_effect=VoyageError(
            "Synthetic configured billing stop", status_code=403, billing=True))
        with patch.object(runner.os, "getenv", return_value="synthetic-test-credential"), \
             patch.object(runner.VoyageTokenizer, "load", AsyncMock(return_value=FakeTokenizer())), \
             patch.object(runner, "PineconeFull", return_value=Context(pinecone)), \
             patch.object(runner, "VoyageEmbeddings", return_value=Context(object())):
            result = await self.worker.run()
        self.assertEqual(result, 2)
        status = json.loads((self.directory / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "failed")
        self.assertTrue(status["detail"]["billing_limit"])
        self.assertEqual(status["detail"]["http_status"], 403)
        self.assertIn("finished_at", status)
        pinecone.ensure_index.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
