"""Offline durability and integrity contracts for full-ingest checkpoints."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.services.ingest_checkpoint import Checkpoint, atomic_json, single_worker


CONFIG = {
    "model": "voyage-4", "dimension": 1024,
    "chunk_tokens": 7000, "batch_tokens": 7500, "batch_items": 100,
    "tokenizer_revision": "test-revision", "chunker_revision": "test-revision",
    "index_name": "smart-medication-drugs",
}


class FakeTokenizer:
    def count(self, text):
        return len(text.split())


def chunk(code, suffix="1", text="public drug text"):
    return {
        "id": f"{code}-efficacy-{suffix}",
        "text": text,
        "metadata": {"product_code": code, "drug_name": f"약{code}",
                     "chunk_type": "효능효과", "text": text,
                     "source": "public-test"},
    }


def vectors(count):
    return [[1.0] + [0.0] * 1023 for _ in range(count)]


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.checkpoint = Checkpoint(self.directory, dict(CONFIG))

    def tearDown(self):
        self.checkpoint.close()
        self.tmp.cleanup()

    def reopen(self):
        self.checkpoint.close()
        self.checkpoint = Checkpoint(self.directory, dict(CONFIG))

    def seed_product_and_batch(self, code="12345", count=1):
        self.checkpoint.save_page("easy", 1, {
            "total": 1, "page": 1, "size": 100,
            "items": [{"itemSeq": code, "itemName": f"약{code}"}],
        }, "itemSeq")
        self.checkpoint.save_chunks(code, [chunk(code, str(i)) for i in range(1, count + 1)],
                                    FakeTokenizer())
        batch = self.checkpoint.next_batch()
        self.assertIsNotNone(batch)
        return batch

    def test_single_worker_lock_is_exclusive_and_released(self):
        with single_worker(self.directory):
            with self.assertRaisesRegex(RuntimeError, "worker"):
                with single_worker(self.directory):
                    pass
        with single_worker(self.directory):
            pass

    def test_config_and_manifest_mismatch_refuse_resume(self):
        altered = dict(CONFIG, dimension=768)
        with self.assertRaisesRegex(ValueError, "configuration mismatch"):
            Checkpoint(self.directory, altered)
        manifest = self.directory / "manifest.json"
        manifest.write_text(json.dumps(altered), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "manifest mismatch"):
            Checkpoint(self.directory, dict(CONFIG))

    def test_atomic_json_preserves_previous_file_on_replace_failure(self):
        path = self.directory / "state.json"
        atomic_json(path, {"step": 1})
        with patch("app.services.ingest_checkpoint.os.replace", side_effect=OSError("test failure")):
            with self.assertRaises(OSError):
                atomic_json(path, {"step": 2})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"step": 1})

    def test_page_commit_is_atomic_on_missing_code(self):
        with self.assertRaisesRegex(ValueError, "missing its product code"):
            self.checkpoint.save_page("easy", 1, {
                "total": 2, "page": 1, "size": 100,
                "items": [{"itemSeq": "12345"}, {"itemName": "missing"}],
            }, "itemSeq")
        self.assertEqual(self.checkpoint.source_pages("easy"), set())
        self.assertEqual(self.checkpoint.counters()["products"], 0)
        self.checkpoint.save_page("easy", 1, {
            "total": 1, "page": 1, "size": 100,
            "items": [{"itemSeq": "12345", "itemName": "가상약"}],
        }, "itemSeq")
        self.checkpoint.verify_page("easy", 1)

    def test_page_checksum_detects_payload_and_code_tampering(self):
        self.checkpoint.save_page("easy", 1, {
            "total": 1, "page": 1, "size": 100,
            "items": [{"itemSeq": "12345", "itemName": "가상약"}],
        }, "itemSeq")
        self.checkpoint.verify_page("easy", 1)
        original = self.checkpoint.db.execute(
            "SELECT payload FROM records WHERE source='easy' AND page=1 AND pos=0",
        ).fetchone()[0]
        with self.checkpoint.db:
            self.checkpoint.db.execute(
                "UPDATE records SET payload=? WHERE source='easy' AND page=1 AND pos=0",
                (json.dumps({"itemSeq": "12345", "itemName": "다른약"}),),
            )
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.checkpoint.verify_page("easy", 1)
        with self.checkpoint.db:
            self.checkpoint.db.execute(
                "UPDATE records SET payload=?,code='99999' WHERE source='easy' AND page=1 AND pos=0",
                (original,),
            )
        with self.assertRaisesRegex(ValueError, "checksum|code"):
            self.checkpoint.verify_page("easy", 1)

    def test_source_total_drift_and_repeated_page_fail(self):
        first = [{"itemSeq": str(i)} for i in range(1, 101)]
        self.checkpoint.save_page("easy", 1, {
            "total": 200, "page": 1, "size": 100, "items": first,
        }, "itemSeq")
        with self.assertRaisesRegex(ValueError, "totals changed"):
            self.checkpoint.save_page("easy", 2, {
                "total": 201, "page": 2, "size": 100, "items": first,
            }, "itemSeq")
        with self.assertRaisesRegex(ValueError, "repeated"):
            self.checkpoint.save_page("easy", 2, {
                "total": 200, "page": 2, "size": 100, "items": first,
            }, "itemSeq")
        self.assertEqual(self.checkpoint.source_pages("easy"), {1})

    def test_batch_order_membership_and_stable_id_on_resume(self):
        batch = self.seed_product_and_batch(count=3)
        ids = [c["id"] for c in self.checkpoint.batch_chunks(batch)]
        self.assertEqual(ids, sorted(ids))
        self.reopen()
        self.assertEqual(self.checkpoint.next_batch(), batch)
        self.assertEqual([c["id"] for c in self.checkpoint.batch_chunks(batch)], ids)
        with self.checkpoint.db:
            self.checkpoint.db.execute("UPDATE chunks SET payload='{}' WHERE id=?", (ids[0],))
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.checkpoint.batch_chunks(batch)

    def test_unfinished_attempt_becomes_unknown_after_restart(self):
        batch = self.seed_product_and_batch()
        attempt = self.checkpoint.begin_attempt(batch)
        self.assertEqual(self.checkpoint.counters()["embedding_attempts"], 1)
        self.reopen()
        status = self.checkpoint.db.execute("SELECT status FROM attempts WHERE id=?", (attempt,)).fetchone()[0]
        self.assertEqual(status, "unknown")
        self.assertEqual(self.checkpoint.counters()["uncertain_embedding_attempts"], 1)
        self.assertEqual(self.checkpoint.next_batch(), batch)

    def test_embedded_unacknowledged_batch_reuses_vectors_after_restart(self):
        batch = self.seed_product_and_batch(count=2)
        attempt = self.checkpoint.begin_attempt(batch)
        self.checkpoint.save_embedding(batch, attempt, {"vectors": vectors(2), "total_tokens": 42})
        self.reopen()
        self.assertEqual(self.checkpoint.next_batch(), batch)
        saved = self.checkpoint.vectors(batch)
        self.assertEqual([v["id"] for v in saved],
                         [c["id"] for c in self.checkpoint.batch_chunks(batch)])
        self.assertEqual([v["values"] for v in saved], vectors(2))
        self.checkpoint.acknowledge(batch)
        self.assertIsNone(self.checkpoint.next_batch())
        self.assertEqual(self.checkpoint.counters()["chunks_upserted"], 2)
        self.assertEqual(self.checkpoint.counters()["confirmed_provider_tokens"], 42)

    def test_embedding_response_count_dimension_and_usage_are_checked_before_commit(self):
        batch = self.seed_product_and_batch(count=2)
        attempt = self.checkpoint.begin_attempt(batch)
        for index, bad in enumerate((
            {"vectors": vectors(1), "total_tokens": 42},
            {"vectors": [[1.0], [1.0]], "total_tokens": 42},
            {"vectors": vectors(2), "total_tokens": 0},
            {"vectors": vectors(2), "total_tokens": True},
        )):
            with self.subTest(case=index), self.assertRaises((ValueError, TypeError)):
                self.checkpoint.save_embedding(batch, attempt, bad)
        self.assertTrue(self.checkpoint.vectors(batch) is None)

    def test_ack_requires_embedded_batch_and_cannot_accept_unknown_id(self):
        batch = self.seed_product_and_batch()
        with self.assertRaises((ValueError, LookupError)):
            self.checkpoint.acknowledge(batch)
        with self.assertRaises((ValueError, LookupError)):
            self.checkpoint.acknowledge("missing-batch")
        self.assertEqual(self.checkpoint.counters()["chunks_upserted"], 0)

    def test_missing_product_cannot_be_marked_chunked(self):
        with self.assertRaises((ValueError, LookupError)):
            self.checkpoint.save_chunks("not-collected", [chunk("not-collected")], FakeTokenizer())
        self.assertEqual(self.checkpoint.counters()["chunks"], 0)

    def test_saved_vector_corruption_is_detected(self):
        batch = self.seed_product_and_batch()
        attempt = self.checkpoint.begin_attempt(batch)
        self.checkpoint.save_embedding(batch, attempt, {"vectors": vectors(1), "total_tokens": 20})
        with self.checkpoint.db:
            self.checkpoint.db.execute("UPDATE batches SET vectors=? WHERE id=?", (b"corrupt", batch))
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.checkpoint.vectors(batch)


if __name__ == "__main__":
    unittest.main()
